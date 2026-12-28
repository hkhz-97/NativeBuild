# NativeBuild roadmap

**The first milestone is a reliable local check after an edit.** Start with a CLI that reports the first useful error and shows which checks are still pending. The current priority is production builds and complete test suites for existing applications. Before the desktop UI, [qualify a complete workflow without Docker](containerization.md) that combines native checks with Linux containers.

The [CLI](../README.md) packages static files and supports the first local checks. Checked items have local evidence. Open items still need work or external evidence. The identifiers describe reviewable changes, not existing GitHub issues. The two example workloads are synthetic. See the [design](design.md) for boundaries and [upstream research](upstream.md) for source references and regression cases.

## Delivery plan

**Current scope · 23 December 2026.** Focus on local builds, complete test suites and failure detection. Defer DNS and networking work, including the remaining NB-39 checks. Local work can proceed independently. Keep discovery and isolation checks for the later rollout of networked stacks.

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
  C38 -->|port reservations| C39
  C37 --> C40[NB-40]
  C38 -->|volume reservations| C40
  C34 --> C41[NB-41] --> C42[NB-42]
  C38 --> C42
  C39 -->|networked stacks| C42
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

The [Linux CLI](../README.md#build-a-linux-image) has exported both fixture targets on ARM64 using Docker Desktop, Apple Container and a separate rootless BuildKit worker. See the [Docker-free export checks](benchmarks.md#docker-free-image-exports). No native AMD64 worker or application CI reference was available. These results do not authorize a release or a change to any existing build pipeline.

### NB-12 · Explain the route before sending any files

- [x] Start after NB-03. Work in `src/image/plan.rs`, `src/image/context.rs`.
- [x] Show the target, reachable stages, context size, worker and reasoning in `explain`. Mark unresolved details unknown. Keep `build` local by default. In `auto`, require an approved worker for the whole complex build.
- [x] **Test.** Cover ignore overrides, symlinks, conflicting destinations, stage references, inherited triggers and unknown frontends. In `native-only` reject unsupported input with a location when possible.
- [x] **Demo.** Inspect both workloads offline. Compare their file lists with the official frontend on synthetic inputs. Exclude secrets, test data and generated output before transfer.
- [x] **Measure.** Use 10,000 small files. Investigate planning above 2 s median. Require zero network bytes during offline inspection.

### NB-13 · Export an image with an approved worker

- [x] Use the synthetic NB-06 profiles and NB-12 planner. Work in `src/image/apple.rs` and `src/image/buildkit.rs`.
- [x] Normalize OCI archives and layout directories behind one verified result. Bind approval to the selected CLI, platform and worker and isolate client configuration.
- [x] Run both ARM64 fixture builds locally with Apple Container.
- [ ] Run an approved native AMD64 worker. Verify cache isolation across separate worker trust domains.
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
- [x] [Verify authenticated server-rendered content](benchmarks.md#authenticated-rendering) on both disposable applications. Compare normal login, signed-in text, logout and denied access with the revoked session.

### NB-20 · Run the project’s tests

- [x] Run Vitest using the declared project scope. Check file and assertion counts, including skipped and todo tests, against a fresh report.
- [x] Offer an advisory affected run with a broader fallback. Support [explicit Vitest files](benchmarks.md#selected-vitest-files) without a full-suite retry. Keep a passing subset separate from complete verification.
- [x] Compare isolated worker threads and a per-run Node compile cache with the declared test selection. Keep the project defaults for verification.
- [x] Offer separately approved threaded verification and database runs. Preserve stage order, migration checks and incomplete coverage reporting.
- [x] Diagnose generated UUIDs in test titles while retaining the exact comparison of test paths, titles and outcomes.
- [x] Start a disposable PostgreSQL cluster and verify the SQL migration filenames on the owned server before running database tests.
- [ ] Match the complete project workflows, including any restart checks and required external services. Record omitted checks explicitly.

[Application A](benchmarks.md#project-a-full-workflow) completed its restart and persistence checks on each side. Its database and transcription service still require Docker for this profile. Three generated titles differ in the literal unit-test comparison. [Application B](benchmarks.md#application-b-paired-workflow) matched all 11,416 test results and verified 84 migrations. Seven skips kept verification incomplete. [Six optional tests](benchmarks.md#additional-seeded-checks-on-application-b) passed separately. The external check remains unverified.

### NB-21 · Verify coverage and speed before desktop work

Use [fast development checks](measurement-template.md#fast-development-checks) for routine changes. The workflow checks approval, failure and recovery. The small Next.js application checks real production output. Keep complete project runs for integration and release decisions. Neither fixture qualifies a release.

- [x] Combine lint, project type generation and compilation, tests and a production build on one approved snapshot. Stop on failure.
- [x] Measure direct and CLI builds and tests. Include inspection time and sampled low, median and peak process-tree CPU and resident memory.
- [x] Read shared inspection inputs once, validate cloned packages in parallel, and measure synchronous cleanup on a real application tree.
- [x] Pass successful project compiler state to the Next.js stage in verification. Test failed checks, interrupted workflows and test teardown that removes the compiler cache.
- [x] Remove duplicate validation before staging a standalone build. Record completion only after a successful export.
- [x] [Compare two releases against npm](benchmarks.md#edited-nextjs-builds) on identical edits. Split large Next.js dependency trees during synchronous macOS cleanup and retain source and output checks.
- [x] Parallelize dependency checks on narrow Next.js installations and include standalone output in cleanup. [Record edited builds](benchmarks.md#application-build-history) with first and subsequent rounds separated.
- [x] Offer an explicitly approved in-place build for trusted checkouts. [Compare edited builds](benchmarks.md#in-place-nextjs-builds) with stock npm and npm using the same Node compile cache setting. Keep isolated builds as the default. [Compare complete local verification](benchmarks.md#local-verification-experiments) in separate trusted checkouts. Use a distinct approval, preserve the declared test selection and reject stale exports.
- [x] Reduce the cost of loading a fresh native compiler copy on eligible Apple silicon systems. Keep each installation private. [Compare six edited compilations](benchmarks.md#compilation-on-edited-reuse-requests) with live HTTP responses and peak CPU alongside elapsed time.
- [x] [Reduce preparation, publication and cleanup time on cache misses](benchmarks.md#final-isolated-cache-misses). Compare with npm using identical worker and compile-cache settings, and investigate peak memory during edited builds.
- [x] [Speed up checkout rechecks](benchmarks.md#checkout-rechecks-on-apple-silicon) while preserving the original hashes. Check fixed digest values and measure source edits with and without large assets.
- [x] [Batch the macOS Node cache checks](benchmarks.md#checking-the-node-cache-and-publishing-exports), compare export worker limits and align the synthetic test with the real cache layout.
- [x] [Measure type generation, compilation and cache handling separately](benchmarks.md#type-generation-and-compiler-timings). Check the same compiler error and recovery on the [small app](measurement-template.md#focused-typescript-check) through NativeBuild, direct Node and npm.
- [x] [Reduce inspection and publication time](benchmarks.md#inspection-and-publication-on-edited-checkouts) while preserving the approved tool order, full lockfile validation and every exported file. Compare the final CLI against both reference runners.
- [x] [Measure Node startup and compiler workers](benchmarks.md#node-startup-and-compiler-workers). Check the last good compiler state on failure, compare unchanged diagnostics and preserve Node's default pool for scheduled jobs.
- [x] [Profile export publication](benchmarks.md#publishing-a-trusted-export-on-macos), validate staged files in batches on macOS and compare complete verification across 24 edits with direct Node and npm.
- [x] [Measure inspection and preparation](benchmarks.md#inspection-and-task-preparation-on-nextjs-edits), preserve approvals across edits and show the effect of runner order in trusted comparisons.
- [x] [Batch prior file metadata on macOS and separate edit order from runner order](benchmarks.md#checking-previous-builds-and-shuffling-runner-order) across 24 matched edits.
- [x] [Check export freshness in batches, isolate Vitest execution and repeat the comparison with a second seed](benchmarks.md#export-freshness-and-vitest-timings).
- [x] [Compare failed, skipped, todo and repaired Vitest cases](benchmarks.md#vitest-without-a-production-build) with npm and direct Node on a disposable app. Offer a separately approved test-only mode for trusted checkouts.
- [x] [Measure process startup, manifest parsing and checkout checks](benchmarks.md#vitest-with-a-node-compile-cache). Compare a separately approved Node compile cache with equal cache settings on npm and direct Node.
- [x] [Measure startup, snapshot preparation and history writes](benchmarks.md#inline-vitest-review-and-startup). Support inline approval of trusted Vitest runs and verify the same outcomes with both test modes.
- [x] [Measure Vitest worker startup and compare explicitly isolated threads](benchmarks.md#isolated-vitest-threads-in-a-trusted-checkout) with both reference runners on repeated fixture edits.
- [x] [Compare two and four workers on mains power](benchmarks.md#vitest-worker-limits-and-checkout-preparation) across 12 test files and measure how checkout preparation scales with the source tree.
- [x] [Measure validation under the checkout lock](benchmarks.md#checkout-checks-and-shared-vitest-imports) and exercise shared imports across the same test identities.
- [x] [Measure CLI launch, inline approval and history writes](benchmarks.md#cli-startup-and-inline-vitest-approval) on the shared import graph. Check plan compatibility and repeat the comparison without diagnostic timers.
- [x] [Measure worker startup and module loading](benchmarks.md#vitest-worker-startup-and-native-imports) with 42 and 282 generated ES modules. Compare the separately approved native import mode against matching Node and npm settings.
- [x] [Measure source capture during Vitest](benchmarks.md#scanning-source-directories-for-vitest) and check approval compatibility across wide directories and same-size edits with preserved timestamps.
- [x] [Measure opening, reading, hashing and validation](benchmarks.md#reading-mixed-size-vitest-inputs) on mixed file sizes. Check both file orders, the larger module graph and the original small files.
- [x] [Test reading files during directory discovery](benchmarks.md#opening-files-during-directory-discovery) on matched flat and nested trees. Check edits, links and approval order.
- [x] [Measure the first failed assertion and final summary](benchmarks.md#time-to-the-first-failed-assertion) through CLI exit, including approval. Compare a fresh failure and another edit with prior Vitest results.
- [x] [Separate preparation and completion costs from Vitest execution](benchmarks.md#vitest-launch-and-exit-costs) on failed edits. Recheck approval after changing the lockfile during review.
- [x] [Compare Node startup and isolated workers](benchmarks.md#matched-vitest-startup-and-worker-time) at matching checkout and cache paths. Make paired edits reproducible in a single quick check.
- [x] [Measure validation with an older Node cache](benchmarks.md#vitest-checkout-validation). Remove redundant scans before standalone tests and check links introduced during inline review.
- [x] [Compare repeated edits to a selected Vitest file](benchmarks.md#selected-vitest-files-in-a-trusted-checkout) in isolated and trusted checkouts. Preserve exact file coverage, separate approvals and advisory results.
- [x] [Measure single-file startup and asset handling](benchmarks.md#public-assets-in-standalone-vitest-checks). Keep public assets in the approval hash and skip staging them for standalone in-place tests. Check that builds still detect publication conflicts.
- [x] [Separate CLI launch and approval time](benchmarks.md#cli-startup-and-standalone-test-inputs). Compare an open process with independent commands and stage only the planning inputs for standalone tests. Check that edits to unstaged files still invalidate approval.
- [x] [Batch application directory metadata on macOS](benchmarks.md#batched-application-metadata-on-macos). Verify identical approvals, bounded fallback and rejection of same-size edits with restored timestamps.
- [x] [Measure single-file Vitest and worker startup](benchmarks.md#single-file-vitest-startup-and-cache-checks). Share the prelaunch Node cache scan with trusted file selection on macOS and add a repeatable older-cache check.
- [x] [Compare one, two and 12 files on the same fixture](benchmarks.md#vitest-file-selection-and-first-failure-feedback). Time the failure preview and full command separately and verify that the suite runs to completion.
- [x] [Measure successful edits separately](measurement-template.md#compare-repeated-successful-edits) and verify identities, skip, todo, failure and repair across all three runners.
- [x] [Suggest affected test files in the background](benchmarks.md#background-index-and-successful-vitest-edits). Check matching hashes, rapid saves, invalidation, recovery and idle resources.
- [x] [Reuse unchanged file hashes and reverse imports](benchmarks.md#incremental-background-index) in the advisory listener. Compare edits across 30 to 3,000 modules and check every suggestion against a fresh lookup.
- [x] [Measure index startup, forced full rereads and periodic idle cost](benchmarks.md#background-index-startup-and-full-scans). Preserve byte counts and deterministic hashes across serial and parallel reads.
- [x] [Measure five idle index cycles and repeat successful Vitest edits](benchmarks.md#passing-vitest-edits-and-generated-types). Check generated Next.js types in batches and [reproduce the workload without a build](measurement-template.md#check-generated-nextjs-types).
- [x] [Compare repeated Vitest requests in fresh and retained processes](benchmarks.md#vitest-host-reuse). Exercise a same-size dependency edit, isolation, stale approval refusal and memory use at rest.
- [x] Add an [opt-in foreground Vitest session](../README.md#keep-vitest-warm-between-edits) with a new approval for every run. Check invalidation, cancellation and idle shutdown. [Compare repeated edits](benchmarks.md#approved-vitest-sessions) with one-shot NativeBuild, direct Node and npm on the pinned fixture.
- [x] [Compare full-suite warm Vitest reruns](benchmarks.md#warm-vitest-reruns), including the first request and resumption after idle. Measure transform reuse, heap settings and approval costs.
- [x] [Measure checkout checks with 282 extra imports](benchmarks.md#rechecking-approved-session-inputs). Bound open files to one approved request and verify replacements, in-place edits and low file limits.
- [x] [Trace session setup, history and host costs](benchmarks.md#compact-vitest-session-requests). Compare paired stage times and check transform reuse near the request limit. Verify changes during both cold and warm runs.
- [x] [Measure session checks on flat and nested trees and above 2,048 inputs](benchmarks.md#rechecking-large-vitest-worktrees). Check open files during approval, execution and idle under different file limits.
- [x] [Reuse transforms when the complete digest list fits in 256 KiB](benchmarks.md#vitest-transform-reuse-above-2048-inputs). Compare the previous file-count limit, nested paths and oversized requests. Verify full invalidation and recovery on the same host.
- [x] [Profile macOS session review and snapshot creation](benchmarks.md#reader-concurrency-in-approved-vitest-sessions). Compare reader counts on flat and nested trees and check the effect on complete test requests.
- [x] [Compare directory depth at fixed path length](benchmarks.md#directory-depth-and-vitest-fixture-checks). Check relative file opens against the current engine and separate benchmark verification from runner time.
- [x] [Compare the 2 MiB semi-space with the runtime default](benchmarks.md#vitest-session-heap-settings-on-larger-suites) on 12, 24 and 48 test files. Measure first failure, passing edits, active time and idle memory.
- [x] [Prioritize one changed test after a passing session](benchmarks.md#first-failure-after-editing-one-test-file). Check first failure, complete reruns, shared imports, retries and repairs.
- [x] [Compare 273 connected TypeScript modules](measurement-template.md#compare-preflight-on-a-larger-typescript-project) with small-project controls. Verify the compiler's input digests and repeat source checks with a low file limit.
- [x] [Separate TypeScript initialization and program creation](measurement-template.md#separate-typescript-startup-from-program-creation). Match edited runs by round and report wins, median time differences and relative changes against each reference.
- [x] [Keep the compiler warm across individually approved preflights](benchmarks.md#approved-preflight-sessions). Check fresh inputs, recovery, cancellation, idle cost and one-shot fallback on both disposable projects.
- [x] [Measure downstream TypeScript errors and repairs](benchmarks.md#returning-after-a-preflight-type-error). Check the first diagnostic, final event, test status, last good state and shutdown with surviving workers.
- [x] [Compare local verification through a type error and a repaired production build](benchmarks.md#failed-type-checks-and-repaired-production-builds) on the offline app. Repeat cold and warm starts, validate test identities and serve the edited route on every successful build.
- [x] [Keep TypeScript loaded through repeated local verification](benchmarks.md#keeping-typescript-warm-through-production-builds) on the offline app. Check individual approvals, failure recovery, fresh output, idle memory, interruption and one-shot fallback.
- [x] [Measure compiler and build memory separately](benchmarks.md#compiler-memory-during-production-verification). Compare two verification releases with the same edits, outputs and scheduler conditions.
- [x] [Identify the Next.js parent and its descendants at the sampled build peak](benchmarks.md#nextjs-process-memory-during-verification). Support a [single verification session](measurement-template.md#profile-one-verification-session) with cold and warm controls, a type error and a repair.
- [x] [Measure Next.js build phases](benchmarks.md#nextjs-build-phases-during-verification) on cold, warm and repaired builds. Separate compilation, the framework's own type check, page data, static generation and standalone packaging without adding overlapping work twice.
- [x] [Time configuration and compilation separately](benchmarks.md#typescript-launches-inside-nextjs) within the Next.js TypeScript check. Keep the extra clocks confined to a disposable diagnostic session.
- [x] [Compare compiler reuse](benchmarks.md#replaying-the-nextjs-compiler-command) on the generated Next.js inputs. Check both source and route failures, recovery, timing and resident memory.
- [x] [Share the compiler during complete verification](benchmarks.md#sharing-the-compiler-during-verification) on the disposable app. Check fallback, cancellation, late errors, HTTP output and time to repair against the stock launcher, direct Node and npm.
- [x] [Measure the larger verification graph](benchmarks.md#verification-with-a-larger-typescript-graph), compare the Next.js V8 pool and isolated Vitest threads separately and verify worker identities.
- [x] [Compare expanded Vitest verification](benchmarks.md#expanded-vitest-verification) across pools, worker counts and loaders. Measure thread startup, shutdown and the time to dispatch the build.
- [x] [Repeat cold verification on fresh checkouts](benchmarks.md#repeated-cold-verification-and-nextjs-configuration). Compare both compiler calls, publication and whole requests, including fallback and changed inputs.
- [x] [Load the shared compiler during type generation](benchmarks.md#loading-typescript-during-type-generation). Separate the import from program creation and verify the failure, cancellation and retry paths on fresh checkouts.
- [x] [Prepare Vitest bytecode during type generation](benchmarks.md#preparing-vitest-bytecode-during-type-generation). Reverse the runner schedule, time Vitest separately from validation and compare both releases with the same loader.
- [x] [Time the first failed project check](benchmarks.md#first-typescript-error-in-a-running-verification-session). Separate generation and compiler feedback, check recovery, and compare bounded read handles on the same edits.
- [x] [Time isolated verification through PostgreSQL teardown](benchmarks.md#isolated-verification-with-postgresql) on a generated application. Check the migrated value, test identities and published HTTP response after an edit.
- [ ] Compare failures, skips and test identities with each complete reference workflow. Run repeated cold, warm and edited pairs. Keep the release checks in place.
- [ ] Demonstrate a substantial, repeatable reduction in time to feedback and full workflow time without dropping checks. Investigate setup overhead and resource regressions before enabling the desktop phase.

The [full workflow on application A](benchmarks.md#project-a-full-workflow) finished earlier with the hybrid runner on the first pair and later on the warm and edited pairs. It still delegates several stages to project scripts. The [cold comparison on application B](benchmarks.md#application-b-paired-workflow) took 410.6 seconds with NativeBuild and 400.0 seconds with npm. Seven skipped tests prevented a complete verification.

In [six isolated edits](benchmarks.md#final-isolated-cache-misses), the CLI reduced preparation, publication and synchronous cleanup on every edit. The paired median saving across the entire command was 1.34 seconds against the earlier release. npm remained 1.13 seconds faster. The [additional cleanup split](benchmarks.md#snapshot-cleanup-with-application-dependencies) was discarded. The [four-worker comparison](benchmarks.md#cleanup-after-a-production-build) reduced cleanup on both dependency trees.

In a [trusted local verification](benchmarks.md#repeated-verification-of-a-trusted-checkout), NativeBuild beat npm on 24 of 24 edits and direct Node on 8 of 24. This fixture has 16 assertions and no external services.

On the [six-test development app](benchmarks.md#trusted-verification-overhead), parallel inventories and a smaller staging check saved 20.0 ms across the affected filesystem operations. With the new lockfile handling included, full verification beat npm on 24 of 24 edits by a paired median of 755.8 ms. Direct Node remained 56.6 ms faster at the paired median.

The [directory checks](benchmarks.md#directory-checks-during-trusted-verification) saved a further 4.77 ms on the measured filesystem steps. In that trial full verification beat npm on 23 of 24 edits and direct Node on 12 of 24. The gap with direct Node was inconclusive.

[Balancing independent directories](benchmarks.md#balancing-directory-checks) saved 12.57 ms across four filesystem steps at the paired median. In that full verification NativeBuild beat npm on all 24 edits by a paired median of 789 ms. Direct Node was 63 ms faster than NativeBuild. Publication still took 35 ms at the median. Use the [standalone export test](measurement-template.md#time-trusted-export-checks-without-nextjs) for development.

The [checkout benchmark](measurement-template.md#time-checkout-rechecks-without-nextjs) runs without Node. On Apple silicon, [seven source rechecks](benchmarks.md#checkout-rechecks-on-apple-silicon) fell from 757.5 to 182.7 ms with 24 MiB of assets. Median CPU rose from 101% to 581% during those checks. On the small app the checks fell from 6.39 to 3.69 ms. In full verification NativeBuild beat npm on six of six edits and direct Node on three of six. The result against direct Node remains inconclusive.

[Checking the Node cache and publishing exports](benchmarks.md#checking-the-node-cache-and-publishing-exports) took 8.28 ms less across the measured filesystem steps at the paired median. Six readers increased sampled peak CPU. In complete verification on the small app, NativeBuild beat npm on all six edits by a paired median of 761 ms. Direct Node won five of six and was 85 ms faster at the paired median. The desktop release gate remains open.

The [six-edit comparison with separate compiler timings](benchmarks.md#type-generation-and-compiler-timings) matched all six assertions and HTTP responses. NativeBuild beat npm on all six edits by a paired median of 723 ms. It won three against direct Node and took 53 ms longer at the paired median. Transferring incremental state took 1.93 ms at the median. A 24-edit check found no reliable effect from moving the build-info file.

The [inspection and publication trials](benchmarks.md#inspection-and-publication-on-edited-checkouts) reduced repeat inspection time by 10.0% on the bundled lockfile and 33.8% on a larger synthetic one. Publication saved 2.26 ms at the paired median. In complete verification NativeBuild beat npm on all six edits by a paired median of 790 ms, while direct Node won five and was 86 ms faster.

[Compiler tuning](benchmarks.md#node-startup-and-compiler-workers) saved a paired median of 27.87 ms across 24 edited standalone type checks. All 24 improved, with higher sampled peak CPU. Complete verification beat npm on all six edits by a paired median of 840 ms. NativeBuild and direct Node each won three.

[Batched export checks](benchmarks.md#publishing-a-trusted-export-on-macos) saved a paired median of 2.97 ms in publication on the small app. Complete verification beat npm on all 24 edits by 18.0% at the paired median. Against direct Node the build stage won 21 of 24 edits, but the whole command won eight. The 16 ms paired difference favored direct Node and the interval included zero.

[Task preparation](benchmarks.md#inspection-and-task-preparation-on-nextjs-edits) took 13.5% less time at the paired median through the first lint command on 72 edits. Across 24 edits the candidate beat npm every time, with an 18.4% paired median saving. It beat direct Node 14 times, including 10 of 12 when it ran earlier and four of 12 when it ran later. The 7.52 ms paired advantage over Node remains inconclusive. The final build with worker fallback won all six follow-up edits against npm and two against direct Node.

[Previous build checks](benchmarks.md#checking-previous-builds-and-shuffling-runner-order) took 15.3% less time at the paired median across 48 replays. With independently shuffled edits and runner orders, NativeBuild beat npm on all 24 edits by a paired median of 18.6%. The build stage beat direct Node on all 24 edits. Complete verification beat direct Node on 13 edits, with a paired median saving of 20.21 ms and an interval that includes zero. The earlier order gap narrowed in this session.

[Export freshness checks](benchmarks.md#export-freshness-and-vitest-timings) saved a paired median of 0.45 ms in publication on the small app and 3.22 ms on a larger synthetic tree. With the second seed, NativeBuild beat npm on all 24 edits by a paired median of 18.0%. The build stage beat direct Node on 22 edits. Complete verification beat direct Node on 13 edits, with a paired median saving of 5.86 ms and an interval that includes zero. The test stage cost an extra 3.18 ms at the paired median. The median time outside the four stages was 59.92 ms, including 27.60 ms for publication.

[Standalone cloning](benchmarks.md#standalone-cloning-and-asset-checks) took longer than concurrent asset validation in all 48 timed replays. Neither export change consistently improved total filesystem time. We kept both validation passes.

[Trusted Vitest](benchmarks.md#vitest-without-a-production-build) matched the expected failures, skips, todo and recovery in both isolated and in-place comparisons. Across two comparisons of 18 cases each, the in-place test beat npm on all 36. The installed release saved a paired median of 27.2% against npm and trailed direct Node by 11.56 ms.

[Node bytecode caching](benchmarks.md#vitest-with-a-node-compile-cache) cut repeat time by 7.1% on the final disposable fixture comparison. All 450 executions across three comparisons agreed on test identities, outcomes and exit codes. With the cache enabled on all runners, NativeBuild beat npm by 26.1% and trailed direct Node by 13.86 ms at the paired median. The first-launch penalty after Cargo also affected `--help`. Checkout input checks took less than 1 ms combined at the median.

[Inline Vitest review](benchmarks.md#inline-vitest-review-and-startup) saved 2.62 ms at the paired median over 48 edits. With matching Node caches, NativeBuild beat npm on all 48 and trailed direct Node by 11.02 ms at the paired median. Time outside the execution phase fell 31.2% in the traced comparison. Total time fell 1.0% across the two untraced comparisons.

[Isolated Vitest threads](benchmarks.md#isolated-vitest-threads-in-a-trusted-checkout) reduced worker startup from 181.89 to 46.76 ms in the probe. On battery, the opt-in in-place mode saved 27.9% over NativeBuild’s default pool across 48 fixture edits. With the same pool and Node caches, NativeBuild beat npm on all 48 and trailed direct Node by 15.68 ms at the paired median.

[On mains power](benchmarks.md#vitest-worker-limits-and-checkout-preparation), four workers saved 21.5% over two on the synthetic 246-test suite. In a separate comparison with 256 additional source files, copying fewer files during checkout preparation saved 4.9%. Across three workloads NativeBuild beat npm on all 72 edits. Direct Node led by paired medians of 7.11 ms on six tests, 8.88 ms on 246 tests and 17.69 ms with the additional sources.

[Shared imports and checkout checks](benchmarks.md#checkout-checks-and-shared-vitest-imports) added 42 modules without changing the 246 test identities. NativeBuild finished ahead of npm on 46 of 48 edits. Its 10.43 ms gap to direct Node on the module graph was inconclusive. With 256 additional source files, Node led by 15.59 ms. We retained the optional clocks and discarded the three performance experiments.

[Startup and approval measurements](benchmarks.md#cli-startup-and-inline-vitest-approval) showed that buffering the plan and overlapping compiler discovery with hashing each saved less than 0.1 ms in the affected step. The total change was inconclusive. NativeBuild finished ahead of npm on 45 of 48 edits and direct Node on 23.

[Native Vitest imports](benchmarks.md#vitest-worker-startup-and-native-imports) saved a paired 10.7% over NativeBuild’s ordinary thread mode on 282 modules. Across 48 edits with matching native imports, NativeBuild led npm by 88.34 ms and trailed direct Node by 28.22 ms. The option remains experimental.

[Directory scanning](benchmarks.md#scanning-source-directories-for-vitest) took 18.8% less time and source capture improved by 0.68 ms at the paired median on the larger fixture. The change in total time was inconclusive. The release binary beat npm on 46 of 48 edits and trailed direct Node by a paired 18.39 ms.

[Mixed-size source checks](benchmarks.md#reading-mixed-size-vitest-inputs) saved a paired 3.39 ms on the 100-file fixture. The gain was 2.20 ms when the largest input already came first. The original 282-module case with small files showed no clear capture gain.

[Opening files during discovery](benchmarks.md#opening-files-during-directory-discovery) in two early batches saved 1.49 ms in source capture across 48 nested edits. Without timers, the candidate finished ahead of the release on only 11 of 24 edits. Median sampled memory increased. We kept both fixture layouts and the existing engine.

[First failure feedback](benchmarks.md#time-to-the-first-failed-assertion) arrived earlier on all 72 paired edits with prior Vitest results. The native-import reporter saved 104.87 ms, 152.62 ms and 100.74 ms at the paired medians. A fresh Vitest cache showed no clear benefit. With the same reporter and prior results on each runner, NativeBuild showed the assertion 102.95 ms ahead of npm and 14.11 ms behind direct Node at the paired median.

[Vitest launch and exit costs](benchmarks.md#vitest-launch-and-exit-costs) now have separate clocks for failed and successful tests. On the large lockfile, reusing an identical parse saved 1.46 ms before launch across 48 paired edits. Deferring the UUID matcher saved 0.11 ms after Vitest. Total time against the previous release was inconclusive. Across 72 release edits NativeBuild finished ahead of npm on 70 and direct Node on 20. The paired median gap to Node was 14.15 ms.

The [matched 24-edit check](measurement-template.md#compare-repeated-failing-edits) took 63.21 seconds including setup and recovery on battery. NativeBuild finished earlier than npm on every edit and earlier than Node on 11. The paired median difference against Node was +3.68 ms with an interval spanning zero. The timing probe measured nearly identical Node startup costs and 18.99 ms of NativeBuild work outside the child at the median. No runtime change passed this round.

[Standalone Vitest checkout validation](benchmarks.md#vitest-checkout-validation) saved 4.30 ms at the paired median across 48 edits with 4,096 extra Node cache files. We saw no clear reduction in whole-command time against the previous release. On an ordinary cache NativeBuild finished earlier than npm on 23 of 24 edits and earlier than direct Node on 14. The interval against Node still spans zero.

[Selected file checks in a trusted checkout](benchmarks.md#selected-vitest-files-in-a-trusted-checkout) took 353 ms at the median across 24 edits, down from 1,875 ms for the isolated command. In two separate comparisons with matching caches and threads, NativeBuild finished ahead of npm on all 48 edits. Direct Node led on 38. The paired median gaps to Node were 18.17 ms and 15.29 ms.

[Standalone in-place tests](benchmarks.md#public-assets-in-standalone-vitest-checks) now skip the private publication copy. With 576 extra static files, the paired median saving against the previous release was 75.25 ms (16.4%). The base fixture showed a smaller reduction in preparation and cleanup, with no clear change in total time. That base check beat npm on all 24 edits. Direct Node led on 22 with a paired median advantage of 13.24 ms.

[Staging only the planning inputs](benchmarks.md#cli-startup-and-standalone-test-inputs) saved 51.17 ms at the paired median across 24 edits on a fixture with 288 extra scripts and 288 migration files. Keeping the CLI open saved about 5.9 ms outside Vitest but gave inconclusive results through completion. The release still starts a fresh CLI for every command.

[Batching directory metadata on macOS](benchmarks.md#batched-application-metadata-on-macos) saved 1.03 ms on the flat source tree and 2.59 ms on the nested tree across three scans at the paired median. The fresh command improved on the nested tree. The flat command result was inconclusive. On two sets of 24 base edits, NativeBuild beat npm every time. Direct Node still led by 10.33 and 7.90 ms at the paired median. The laptop changed power sources during the base checks.

[Timing the single-file worker](benchmarks.md#single-file-vitest-startup-and-cache-checks) showed no clear difference in Node or worker startup. Sharing the prelaunch cache check with trusted file selection saved 1.52 ms during preflight and 1.23 ms overall outside Vitest on 48 edits with 4,096 older cache entries. The first release comparison showed a 7.24 ms slowdown. Two more comparisons split 96 wins evenly. The full command result remains inconclusive.

[One, two and 12 files on the same fixture](benchmarks.md#vitest-file-selection-and-first-failure-feedback) took about 12 ms outside Vitest at the median in each scope. On the full cached thread task with Vitest 4.1.12 the first failed assertion appeared 329 ms earlier at the paired median across 24 edits. Completion time against the previous release was inconclusive. The task requires a new approval when the preview applies.

[Successful edits](benchmarks.md#repeated-passing-edits) finished ahead of npm on 60 of 72 pairs. Direct Node led for one and two files. The full suite comparison with Node was inconclusive under high load.

The [background test index](design.md#background-test-index) is opt-in. On the 301-module fixture the listener returned the expected test file in 21.76 ms at the median. On the smaller fixture we found no clear advantage over a fresh lookup. Suggestions are advisory and never start a job.

On the [larger fixture](benchmarks.md#incremental-background-index), reading inputs accounted for 70.52 ms of a 73.48 ms median scan. The updated macOS listener read one 30-byte file per edit. Median time to a suggestion fell from 197.07 ms to 30.72 ms on 3,000 modules and 16 MiB of assets. All 96 release comparisons matched a fresh scan. The 30-module case was inconclusive. Inspection and execution still capture inputs independently.

[Paired full scans](benchmarks.md#background-index-startup-and-full-scans) on that larger fixture showed 21.3% quicker launches and 21.2% quicker forced directory rereads. Each operation used about 21–22% more CPU time. The index limits parallel work to two readers and keeps scheduled rereads serial. On single edits, the paired median saving was 8.2%. Idle CPU averaged about 0.3% in both short observations. The 30-module comparison was inconclusive.

The [longer idle and Vitest comparison](benchmarks.md#passing-vitest-edits-and-generated-types) covered five periodic index checks per listener. Both averaged about 0.34% CPU with no spurious updates. With 2,048 generated declarations, batched validation reduced time outside Vitest by 31.2%. The complete command showed no clear improvement against the previous release. NativeBuild finished ahead of npm on 22 of 24 successful edits. The comparison with direct Node was inconclusive.

The [warm Vitest experiment](benchmarks.md#vitest-host-reuse) reduced time to a complete report by 40.6–42.1% over fresh API hosts on all three paired series. Reusing the host also kept memory resident between edits. These measurements cover a pinned fixture. The ordinary one-shot CLI starts a separate process for each approved command.

The [approved session](benchmarks.md#approved-vitest-sessions) reduced median paired feedback time for repeated edits by 43.5% against one-shot NativeBuild, 41.0% against fresh direct Node launches and 55.1% against fresh npm launches. Median idle RSS ranged from 192.6 to 203.9 MiB. Keep sessions opt-in and short-lived.

[Warm reruns](benchmarks.md#warm-vitest-reruns) reduced median idle RSS from 195–204 MiB to 138–139 MiB. The updated session took 1.3–2.9% less time per passing edit than the earlier session. Vitest’s manual rerun still led by 8.9–13.4 ms at the paired median.

[Rechecking approved inputs](benchmarks.md#rechecking-approved-session-inputs) reduced the combined checkout checks from about 5.8 to 2.0 ms with 282 extra imports. The paired median edit improved by 4.19–5.38 ms against the previous release. One interval included zero. The small graph showed no consistent improvement. Warm Vitest led by 8.93–10.11 ms on the small graph and 15.42–15.66 ms on the larger graph.

[Sending the checkout path once](benchmarks.md#compact-vitest-session-requests) kept all 1,845 input digests within the message limit. The previous release dropped the entire list. Each of 48 paired edits ran faster, with median savings of 40.46 and 40.77 ms in opposite orders. The small fixture showed no measurable change. Warm Vitest still led by about 67 to 70 ms on the wide checkout.

[Reusing open files during validation](benchmarks.md#rechecking-large-vitest-worktrees) reduced time outside the supervised host from about 65 ms to 47 ms on the 1,845-file fixture. Each passing edit saved a median 20–23 ms on the flat checkout and 16–18 ms on the nested checkout. Review and snapshot creation still took about 32 ms combined. The CLI released its file handles after each run. The host retained 296 transforms at 2,048 files and none at 2,049. The full list for 2,101 files would have used 189,506 of the 262,144 available bytes. Median edits improved, but one complete session was slower.

[Checking the complete request size](benchmarks.md#vitest-transform-reuse-above-2048-inputs) kept 296 verified transforms at 2,900 files on the test fixture. A 2,910-file request exceeded 256 KiB and cleared them all. On the 2,101-file checkout the new release finished sooner in 46 of 48 paired edits and saved 1.13–1.16 seconds per 30-request session. Manual warm Vitest still led by about 62 ms per edit.

[Using four readers on large macOS sessions](benchmarks.md#reader-concurrency-in-approved-vitest-sessions) reduced peak sampled CPU on the nested 2,101-file checkout from 600.9% to 422.6%. The median paired edit saved 5.61 ms. The flat checkout results were inconclusive. Manual warm Vitest led by 58–62 ms on these battery-powered runs. Opening files accounted for most of the time the workers spent collecting inputs.

[Opening files through their parent directories](benchmarks.md#directory-depth-and-vitest-fixture-checks) produced no repeatable gain over full paths. The engine keeps its existing readers. Checking each folder once per pass in the benchmark reduced elapsed time on the deepest fixture from 41.39 to 24.08 seconds in one comparison. This saves development time outside the CLI.

[The 48-file suite](benchmarks.md#vitest-session-heap-settings-on-larger-suites) used 151.8 MiB of median idle RSS with the current 2 MiB semi-space and 209.6 MiB at Node’s default. Edit timing was inconclusive. The default finished both active workloads sooner. Manual warm Vitest still led by 14.06 ms per paired edit. [Moving the failing file earlier](benchmarks.md#does-file-order-delay-failure-feedback) moved the preview from about 6 ms to about 750 ms before the reply.

[Running one changed test first](benchmarks.md#first-failure-after-editing-one-test-file) brought median failure feedback from 799.84 to 45.50 ms across 12 matched edits to the 48-file suite. All tests still ran. Full reply times varied with load. The change did not reliably help when an import broke an unchanged test.

The [18 December comparison with npm and direct Node](benchmarks.md#nativebuild-versus-npm-and-direct-node) separates full verification, one-shot tests and retained sessions. On six edited verifications NativeBuild beat npm five times and direct Node twice. Queue wait was zero. In the last complete application comparisons, npm led on the warm and edited runs for application A and the only cold run for application B.

The [application A timing breakdown](benchmarks.md#where-the-application-lost-time) puts 31.1 seconds of the 118.9-second edited deficit on the unit admission clock. Database and live checks together took 71.8 seconds longer under project scripts. These are single observations. The underlying causes of the database and live differences remain open.

The [single-approval comparison](benchmarks.md#single-approval-application-checks) reduced the median for lint, type generation, TypeScript and Vitest from 1,945 ms to 696 ms on ten matched edits. It finished earlier than npm on seven edits and direct Node on one. Workflow queue wait was zero. This opt-in path requires independent checks in a trusted checkout. The default commands retain their existing isolation.

The [private TypeScript bytecode cache](benchmarks.md#compiler-bytecode-in-trusted-preflight) saved a paired median of 28.5 ms over the previous release across twelve edits. The [first compiler error](benchmarks.md#first-compiler-error-and-repair) arrived about 38 ms sooner at the paired median in two eight-edit comparisons with matching task discovery. Repair times were inconclusive. In the five-route comparisons, preflight finished ahead of npm on all ten edits with either reference configuration. It beat direct Node on four default edits and none with persistent reference caches. Peak CPU and RSS exceeded both references.

The [21 December preflight measurements](benchmarks.md#inline-preflight-and-disposable-lint-bytecode) separated inspection, scheduling, execution and cleanup. The [four input checks](benchmarks.md#source-validation-timings) took 2.16 ms combined at the median, including 1.80 ms of source comparisons. Disabling disposable ESLint bytecode and using inline review reduced median time outside the type check from 28.4 to 16.3 ms across 16 edits. Inline preflight beat npm on all ten edits in each five-route comparison. It won four against default Node and none against Node with a persistent compile cache. The cached Node advantage was 35.5 ms at the paired median.

On the [273-module project](benchmarks.md#preflight-on-273-typescript-modules), preflight kept a bounded set of source files open for each run. Four source comparisons fell from 15.32 to 6.88 ms at the median. Splitting private cleanup across two threads reduced its median from 13.87 to 11.18 ms. With persistent reference caches, NativeBuild beat npm on four of six edits and direct Node on one of six. Two small-project controls were slower than the previous release. Host load varied and the scheduling experiment did not explain the compiler gap.

The [TypeScript traces](benchmarks.md#typescript-startup-and-program-creation) point to program creation. Over six edits the paired median gap against direct Node was 114.4 ms on the larger project and 76.8 ms on the small one. The gap before the first event was 4.3 ms and -7.9 ms respectively. The small-project regression did not repeat, but load remained high. A separate cache for Vitest won only six of twelve edits, so we dropped it. Without tracing, preflight beat npm on five of six edits and direct Node on two of six.

The [dependency path comparison](benchmarks.md#compiler-dependency-layout) found a paired median difference below 1 ms on both projects. The [small-project repeat](benchmarks.md#scheduling-and-release-controls) favored the previous release by 10.8 ms across twelve edits. The current CLI [beat npm on six of six preflights](benchmarks.md#current-preflight-against-node-and-npm) and lost all six to direct Node.

The [retained compiler experiment](benchmarks.md#repeated-compilation-on-fresh-snapshots) saved a paired median of 221.6 ms on 24 edits across fresh snapshot paths. The same process reported the expected type error and its repair. It retained 126.5 MiB at the median over 15 idle seconds. The host depends on a private TypeScript API. One-shot preflight still launches a fresh compiler.

The [approved preflight session](benchmarks.md#approved-preflight-sessions) beat fresh direct Node on 21 of 24 edits and npm on 23 of 24 with 273 extra modules. Active time including startup and shutdown was 17.06 seconds against 20.79 and 24.19 seconds respectively. The retained compiler used an internal TypeScript 5.9.3 entry point. Median session RSS over 15 idle seconds was 209.5 MiB. The session remains opt-in.

[Downstream failures](benchmarks.md#returning-after-a-preflight-type-error) exposed a fixed 300 ms wait when TypeScript failed while tests were running. On macOS the supervisor can now end that wait once it confirms the exited leader is the only group member. The paired median saving after the diagnostic was 284.5 ms over eight controlled failures. Time to the first diagnostic and full repair time remained variable. Temporary ESLint and Vitest bytecode and an explicit idle collection did not show a consistent benefit.

[Local failure and recovery](benchmarks.md#failed-type-checks-and-repaired-production-builds) finished sooner with NativeBuild on six of six cycles against npm with repeated edits and four of six on fresh copies. Against direct Node the result was three of six in each comparison. Direct Node reported the error first on eight of twelve pairs. Each failed command stopped before tests and the build. Every successful verification ran the same six tests and served the expected route.

[Retaining TypeScript during verification](benchmarks.md#keeping-typescript-warm-through-production-builds) brought the diagnostic forward on five of six edits against direct Node and six of six against npm. The session won five full cycles against Node and four against npm. One large delay during a production build put the session behind Node on total active time. The machine was under memory pressure. Keep the command experimental.

[The 8 MiB compiler semi-space](benchmarks.md#compiler-memory-during-production-verification) reduced the retained compiler’s peak by a paired median of 46.0 MiB across six repairs. The complete request’s peak fell in three pairs. During the measured build windows, the rest of the tree accounted for most of the memory. Total cycle time varied in both directions. The compiler-only repeat showed a possible slowdown with the smaller semi-space.

[Profiling the Next.js build](benchmarks.md#nextjs-process-memory-during-verification) now separates the parent, descendants, CLI and retained compiler at the same sampled peak. Limiting the Next.js parent’s V8 semi-space to 8 MiB reduced its reading on only two of six repairs in the first comparison and four of six on AC. The repeat added a paired median of 108.6 ms per repair. We kept the existing build command.

The [AC comparison](benchmarks.md#verification-session-against-direct-node-and-npm-on-ac) finished all six error-and-repair cycles earlier than npm and three earlier than Node. Active time including controls and shutdown was 50.40 s for the session, 56.01 s for Node and 63.48 s for npm. One cycle accounted for 4.48 s of the lead over Node. Node had the faster median first diagnostic and lower peak RSS during edits. The build occupied a median of 59.8% of a session repair. Load varied considerably, so a consistent advantage over Node remains unproven.

The [Next.js phase measurements](benchmarks.md#nextjs-build-phases-during-verification) identified the framework's own TypeScript check as the largest part of all 24 repaired builds. On the existing release it took a median of about 41% of build time in each comparison. A build-scoped V8 pool of eight threads finished five of six repairs earlier in each comparison. The sampled peak RSS per repair rose by paired medians of 28.6 and 38.0 MiB. Keep the existing default. The [Python sampler correction](benchmarks.md#using-one-clock-for-cpu-samples) aligns CPU intervals and elapsed time on a single clock.

[Timing the two TypeScript calls](benchmarks.md#typescript-launches-inside-nextjs) showed that `--noEmit` took a median 85.8% of the Next.js TypeScript phase across six repairs. The six-thread V8 trial finished only three of six repairs earlier. The release keeps Node’s default for the build. In a separate [compiler trace](benchmarks.md#inside-the-second-typescript-process), all 602 file versions matched the preceding project check. Program creation still took 3.78 s of the 4.68 s compiler call on the repair under heavy load.

[Replaying both compiler calls](benchmarks.md#restoring-the-project-checkpoint) with the verification checkpoint policy reduced the median for the pair from 691.7 to 459.4 ms. A single process completed both checks sooner on 23 of 24 edits and caught both late type errors. Peak RSS fell on 23 edits, while median RSS over 15 idle seconds rose from 38.9 to 103.8 MiB. The [replay](measurement-template.md#replay-the-nextjs-compiler-command) excludes the intervening tests and build work. The default verification session still uses the original Next.js check.

[Sharing the compiler during verification](benchmarks.md#sharing-the-compiler-during-verification) is available with `verify-session --share-typescript`. Every request needs fresh approval. Both type checks still run. Compatible Next.js builds reuse the project compiler and other launchers keep their original command. The generated route error, recovery, cancellation and HTTP publication controls passed.

Switching sharing on for the same binary cut the Next.js TypeScript step on all six repairs. The median paired saving for a full repair was 2.01 s. The median sampled peak per repair went from 372 to 417 MiB. Over ten idle seconds the median RSS was 37 MiB with sharing and 39 MiB without it. Memory pressure makes the idle comparison inconclusive.

Across two comparisons on the disposable app, sharing finished 11 of 12 cycles earlier than npm and 8 earlier than direct Node. In the repeat, NativeBuild took a median 5.01 s per cycle, Node 4.72 s and npm 5.18 s. NativeBuild won three of six against Node. A single edit accounted for its entire aggregate lead over Node. This leaves a consistent advantage over Node and full application performance open.

[Verification with 273 additional TypeScript modules](benchmarks.md#verification-with-a-larger-typescript-graph) checks both the generated catalog and the exported route. NativeBuild finished four of six cycles earlier than Node with either Vitest pool. It beat npm on all six cycles with forks and five with threads. In the matched thread comparison the cycle medians were 4.74 s for NativeBuild, 5.15 s for direct Node and 5.62 s for npm. The load varied considerably. The graph increased TypeScript and build work while keeping the six JavaScript tests and the lint rules unchanged.

The optional [isolated Vitest threads](measurement-template.md#compare-verification-with-a-larger-type-graph) saved a paired median of 137 ms in the test stage. Only two of six complete cycles finished earlier than forks on the same release. The eight-thread V8 build experiment improved three builds and two whole cycles. We discarded it. In a separate ESLint comparison on 512 added JavaScript modules, two workers took a paired median of 97.5 ms longer than the default. Keep the existing lint command.

[Expanded Vitest verification](benchmarks.md#expanded-vitest-verification) runs all 246 tests in 12 files, with 282 imported JavaScript modules alongside the TypeScript graph. Comparing four threads with four forks saved a paired median of 221 ms per cycle. Four threads also beat two on five of six cycles. Explicit [native imports](measurement-template.md#compare-expanded-vitest-verification) saved a further paired median of 50.5 ms in Vitest and 26.6 ms per cycle in a separate comparison. They require a suite that works without Vite’s module runner. The gap from Vitest return to build dispatch was 11–12 ms in separate diagnostics. Keep source validation and report processing in place.

Using four threads and native imports, the shared compiler session finished earlier on five of six edited cycles against direct Node and on all six against npm. Direct Node won the single cold control. With Vite the cycle counts were the same and first diagnostics beat direct Node only three times. These disposable checks leave the full application and release comparisons open.

With compiler sharing enabled and both Next.js launchers pinned, the retained compiler now runs `--showConfig` for each build. We [repeated cold verification](benchmarks.md#repeated-cold-verification-and-nextjs-configuration) on fresh checkouts. The cold Next.js TypeScript stage finished earlier on all six paired builds. Whole cold verification finished earlier five times and saved a paired median of 170 ms. The comparable warm and edit-cycle results against the previous release were mixed.

In the fresh three-way comparison with native imports, cold medians were 4.23 s for NativeBuild, 4.30 s for direct Node and 5.02 s for npm. NativeBuild finished earlier than npm on all six cold starts and earlier than Node on four. Warm requests and first diagnostics beat both references on every pair. The initial type generation and project check took 1.65 s at the median and trailed direct Node on five cold pairs. These results cover a generated application.

The [first compiler import](benchmarks.md#loading-typescript-during-type-generation) now runs alongside type generation in approved shared sessions when the optional scheduler is disabled. Generation and validation still precede project compilation. The initial candidate beat the previous release on four of six cold requests. After correcting failure reporting and cleanup, the rebuild won six of six with a paired median saving of 193 ms. First diagnostics in the repeat arrived 35 ms later at the paired median. The [compiler trace](measurement-template.md#separate-typescript-loading-from-program-creation) measured 344 ms of program creation within a 502 ms project command.

The [rebuilt release](benchmarks.md#rebuilt-release-against-node-and-npm) finished cold verification in 4.53 s at the median, compared with 4.56 s for direct Node and 5.15 s for npm. Across both three-way trials, NativeBuild beat Node on seven of twelve cold starts and npm on eleven. Error-and-repair cycles beat Node on eleven pairs and npm on all twelve. The cold lead against Node remains uncertain.

The [reverse-order control](benchmarks.md#reversing-the-cold-runner-order) split cold Turbopack wins evenly against direct Node. The Vitest command itself trailed Node by a paired median of 50 ms. Validation and other test work outside the command took about 9 ms. We retained those checks.

With [explicit Vitest preparation](benchmarks.md#preparing-vitest-bytecode-during-type-generation), a separate process imports the installed Node API during the first approved type generation. Across two trials with the same loader, the cold Vitest command won all twelve pairs against the previous release. Complete cold verification won eleven and saved a paired median of 336 ms. First diagnostics split evenly. The option remains experimental because it runs installed dependency code before a possible type failure.

In the [six-round comparison with the new option](benchmarks.md#full-verification-with-prepared-vitest-bytecode), NativeBuild won all cold requests and error-and-repair cycles against direct Node and npm. Median cold verification took 3.78 s, 4.50 s and 4.95 s respectively. NativeBuild used more median CPU and peak RSS. Warm requests won five pairs against Node and six against npm. These results cover the generated app with 246 tests. Full application qualification remains open.

[Reusing read handles within an approved verification](benchmarks.md#reusing-read-handles-within-an-approved-verification) reduced median time to the first TypeScript error from 642 to 621 ms. All six failed edits and full cycles finished sooner than on the previous release. Removing the compiler's 8 MiB flag split the full cycles six each across two comparisons. We kept the setting.

Across two [sustained comparisons](benchmarks.md#rebuilt-verification-session-against-both-references), NativeBuild completed twelve of twelve cycles before both direct Node and npm. First diagnostics beat Node on eight edits and npm on twelve. Cold controls split evenly against Node. These results cover the generated app with compiler sharing, four Vitest threads, native imports and bytecode preparation enabled.

The [database check](measurement-template.md#time-isolated-verification-with-postgresql) runs in isolation. It cannot use session read handles. On the rebuilt release, an edit took 4.81 s including inspection. Integration began about 1.98 s after CLI launch, including 928 ms for type generation. Both migrations, all seven tests, HTTP publication and teardown passed. This is a starting measurement for the database path.

**NB-21 optimization is paused.** The two remaining release checks still require complete application evidence. Resume work here for a correctness regression or a measured bottleneck in a matched application workflow. Move on to [scheduler qualification](#d3--task-scheduling). A faster isolated step alone cannot qualify a release.

Deferred ideas include reusing bytecode during isolated type generation and using Vitest’s import graph to report failures sooner. Preserve fresh clusters, migrations, approvals, full discovery, test identities and skips, checkout validation, publication and teardown. Keep test ordering advisory and cover shared dependencies, stale edges and missing graphs.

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
- [x] [NB-32](workflow-pilot.md) verifies the disposable two-group workflow and rehearses rollback to direct Node. The [comparison](measurement-template.md#reference-workflow-comparison) covers direct Node and three NativeBuild modes.
- [x] [Repeated workflow checks](workflow-pilot.md#repeat-a-trusted-workflow) share one Node launch across approved attempts. [Measure single runs separately](measurement-template.md#direct-node-and-repeated-workflows) on the same Node executable.
- [x] [One-command review and worker budgets](workflow-pilot.md#review-a-worker-budget) let the pilot prepare workers during service startup. [Compare ordinary and equally configured direct Node](measurement-template.md#single-verification-with-two-workers) before attributing a speedup to the scheduler.
- [ ] [NB-33](measurement-template.md#scheduler-qualification) qualifies the default policy under sustained load and tests rollback. Keep the single heavy lock by default, static scheduling when explicitly enabled and adaptive scheduling opt-in. The [short admission checks](benchmarks.md#static-scheduler-admission-on-local-builds) leave end-to-end overhead unresolved. Track [qualification evidence and remaining limits](benchmarks.md#scheduler-qualification-and-rollback) separately from the [NB-21 release checks](#nb-21--verify-coverage-and-speed-before-desktop-work).

## D4 · Image builds without Docker

- [x] [NB-34](measurement-template.md#offline-container-inventory) inventories container dependencies offline, proposes routes and identifies unknowns. Live compatibility remains open.
- [x] NB-35 exported and verified both ARM64 fixtures with [Apple Container and independent rootless BuildKit](benchmarks.md#docker-free-image-exports), including edits that preserve file size and timestamp.
- [ ] Finish [NB-35 qualification](containerization.md#d4--build-images-without-docker) with clean workers, enough paired samples and separate guest measurements.

## D5 · Container runtime

- [x] NB-36 [runs a verified image by digest](../README.md#run-a-verified-image-on-apple-silicon). Both NB-14 fixtures passed on Apple Container, including the damaged-image controls.
- [ ] Complete [NB-36 runtime measurements](benchmarks.md#verified-container-runs) for warm p95, cold startup and guest resources.
- [x] NB-37 adds [Apple service controls](../README.md#manage-an-apple-container-service), bounded logs, approved guest commands and [recovery after a controller crash](benchmarks.md#apple-service-recovery).
- [x] Complete the [NB-37 100-cycle check](containerization.md#nb-37--manage-long-lived-services) for leaked resources and stop latency.
- [x] NB-38 tracks [service reservations](intelligent-task-scheduler.md#service-reservations) alongside native jobs. [Offline checks](../tests/check_service_scheduler.py) cover a single-slot SQLite verification, cancellation, crash recovery and conflicting resources.
- [ ] Qualify NB-38 with [live mixed workloads and a 60-minute comparison](containerization.md#nb-38--share-the-scheduler-with-native-jobs). The [short benchmark](benchmarks.md#service-scheduling-overhead) measured a simulated reservation.

## D6 · Networks and volumes

- [x] NB-39 adds opt-in [checkout networks](../README.md#connect-services-in-one-checkout), service and alias lookup, and loopback TCP publication. [Offline tests](../tests/check_network_offline.py) cover competing checkouts and interrupted setup.
- [ ] **Deferred** — Qualify NB-39 with [live DNS, cross-checkout isolation, native TCP access and 100 paired probes](containerization.md#nb-39--isolate-networks-and-resolve-service-names).
- [x] NB-40 adds [managed service data and read-only sources](../README.md#keep-service-data-across-restarts). The [offline SQLite comparison](benchmarks.md#sqlite-volume-backup-and-restore) covers detached backups and restores into fresh volumes.
- [x] Qualify NB-40 with [live guest writes, read-only enforcement and recovery for SQLite and PostgreSQL](containerization.md#nb-40--preserve-data-across-restarts) before moving project data.

## D7 · Compose compatibility

- [x] NB-41 resolves [selected Compose services](../README.md#preview-a-compose-stack-offline) offline and reports blockers, missing capabilities and approvals. The [100-service preview](benchmarks.md#offline-compose-preview) met the 500 ms p95 target.
- [ ] Compare the [version 1 cases](containerization.md#nb-41--preview-the-effective-stack) with Docker Compose on a separate reference host and replay the recorded settings on a clean Mac.
- [x] NB-42 adds [reviewed local stacks](../README.md#start-and-stop-a-local-stack). Offline checks cover dependency order, readiness, migration outcomes, cancellation, rollback, profile changes and repeat operations.
- [x] NB-42 supports [replacing one service](../README.md#replace-one-stack-service) with no dependents. Offline tests cover rollback, controller interruption, ownership and recovery on either side of the final readiness check.
- [x] NB-42 supports [parallel startup](../README.md#start-independent-services-together) with separate scheduler admissions. Offline tests verify overlapping guest starts, readiness ordering, capacity limits and cleanup.
- [x] NB-42 passed a [disposable Apple stack rehearsal](benchmarks.md#disposable-apple-stack) using verified guest addresses. A single migration survived unchanged `up` and web replacement. Both teardown checks passed.
- [x] NB-39 and NB-42 have [offline application DNS checks](measurement-template.md#test-application-dns-offline) for a disposable Node stack. Further networking checks are deferred under NB-39.
- [ ] Qualify [NB-42](containerization.md#nb-42--reconcile-a-stack) with evidence of simultaneous guest starts, full-suite and failure parity, and matched Docker Compose measurements.

## D8 · Registry, CI, and Docker retirement

- [ ] NB-43 pulls and pushes verified OCI images with explicit destinations and scoped credentials. The [local candidate](containerization.md#nb-43--transfer-images-by-digest) passes against a disposable registry. The live boot and transfer comparison remain open.
- [ ] NB-44 compares the complete Linux workflow with the existing CI reference on each required architecture. Retain the release checks and approvals.
- [ ] NB-45 runs the [clean-machine rehearsal](containerization.md#clean-machine-rehearsal). Prove each required profile works without Docker, including rollback, before proposing removal.

Use the [containerization plan](containerization.md#delivery-order) for dependencies, file ownership, test scenarios, performance budgets, and operator review of new commands. Record CPU and RAM low, median, and peak for native processes, services, and VMs separately. Keep the estimates open until the live runtime and compatibility probes establish the workload.

## E · Desktop

### NB-15 · Control projects and runs from SwiftUI

**28 December 2026 · Preview.** The [desktop preview](../desktop/README.md) runs approved tasks, follows a run from another client and stops it. Its tests replay an unknown schema version, partial output and a reopened window. It started before the prerequisites below were met, so it does not qualify this phase. The [idle measurement](benchmarks.md#registry-boot-image-latency-sessions-and-desktop-idle-use) met the CPU and memory limits. In five runs the app showed a stop after 0.93 to 1.04 s, within the 2 s limit. An automated run of the four demo actions passed on the SQLite and Next.js fixtures. It drives the app model, so the operator still has to click through the demo.

- [ ] Start after NB-21, NB-33, and NB-45. Work in `desktop/Projects/`, `desktop/Runs/`, `desktop/MenuBar/`.
- [ ] Display the branch, tool versions, latest full check, first failure, logs and queue time. Connect to the CLI through local IPC and versioned events.
- [ ] **Test.** Replay events, an unknown schema version, late output and reconnection.
- [ ] **Demo.** Use **Check change**, **Check all**, **Open preview** and **Stop** on both profiles. Close and reopen the window while a task runs. Confirm the same run ID and state.
- [ ] **Measure.** Sample five idle minutes with Activity Monitor. Target less than 1% of one core on average, under 100 MB resident for UI and controller together, no active VMs and stop acknowledgement within 2 s.

### NB-16 · Manage services, images and storage

**28 December 2026 · Partial.** The preview lists services, reads logs and stops a service. Its storage view and [`nativebuild storage`](../README.md#free-disk-space) remove one reviewed Next.js compiler cache. The data view shows volumes, backups, networks and guest limits from `container inventory`. The image view verifies a local OCI folder and exports an image after review. The services view reviews and applies `up` and `down`. It also shows the memory of the commands that the app started, of each guest and in total. The stack tests use a stand-in CLI and no live guest. A real CLI builds the exported test image. A service can stop after 10 idle minutes. This is off by default and works only while the app is open. A [live check](../desktop/idle_live.py) kept a service with an open connection and stopped it after the connection closed. NativeBuild starts no image workers, so it stops none. The full demo and the idle probe remain open.

- [ ] Start after NB-14 and NB-15. Work in `desktop/Services/`, `desktop/Images/`, `desktop/Storage/`.
- [ ] Use the CLI's approved operations and shared scheduler to control stacks and inspect service health, logs, networks, volumes, and VM usage. Preserve the same ownership checks and confirmation rules.
- [ ] Display owned processes, ports, resource use, selected worker, target, digest and cache usage. Offer local export and cleanup of selected reproducible caches only.
- [ ] **Test.** Include a foreign service, pinned worker, active preview and data volume adjacent to the cache.
- [ ] **Demo.** Export one image and clear one cache during a preview. Confirm that the preview, database and other project survive. Show child and VM consumption separately and in total.
- [ ] **Measure.** Stop unused owned workers after 10 idle minutes. Check the process list by minute 11. Repeat the NB-15 idle probe.

## F · Pilot

### NB-17 · Recover from interruptions

**28 December 2026 · CLI part only.** `history` and `stop` now close a run whose controller died without the queue. The run becomes `failed` with `details.interrupted`. [Recovery](../src/core/recovery.rs) compares the PID and its start time, so a reused PID cannot keep a run open. It never signals a worker that survived. The [checks](../tests/check_crash_recovery.py) kill a real controller during a task, the SQLite journey and an image export. They also fill a small disk and crash one of two projects while the other serves its preview. The image worker in the export check is a stand-in. The [recovery times](benchmarks.md#recover-interrupted-runs) meet the 2 s limit. A killed controller used to leave its PostgreSQL server running. The next `history`, `stop` or database task now removes that data, and the server exits by itself within about two minutes. A [test](../tests/check_crash_recovery.py) with PostgreSQL 18 covers this and repeats the check. A killed image build used to leave its staging folder and temporary Apple image behind. The next build with that worker now removes both, but only after a surviving worker has exited. This was checked with five interrupted builds on Apple Container and with a stand-in worker in the test suite.

- [ ] Start after NB-16. Work in `src/core/recovery.rs`, `src/services/`, `src/image/oci.rs`.
- [ ] Publish validated output atomically from a temporary location. Recheck ownership before cleaning up after a restart.
- [ ] **Test.** Simulate full storage, interrupted export, a reused process ID and a crash during database tests. No partial image may appear at the final path.
- [ ] **Demo.** Reopen two projects, recover the timeline and flag unfinished runs. Confirm unrelated processes and persistent data survive. Repeat the full check manually.
- [ ] **Measure.** Start with 1,000 synthetic runs on disk. Compare normal startup with NB-16 and investigate a median recovery time above 2 s.

### NB-18 · Rehearse installation and rollback

**28 December 2026 · Local candidate.** [`packaging/build.py`](../packaging/build.py) builds and inspects a package with an ad hoc signature. The [installer](installation.md) updates, rolls back and removes it for one user. The [tests](../tests/install/test_package.py) use synthetic versions. A real package was also installed and removed in a temporary home folder on the build machine. A Developer ID signature, notarization, a second Mac, an older release reading newer state and the startup comparison remain open.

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
| D4 through D7 · Enable a stack | The exact images boot and the supported Compose profile passes restart, isolation and restore checks. Networked profiles also require verified service discovery. | Report unsupported behavior and retain the prior route for that profile. |
| D8 · Start desktop work | NB-21, NB-33, and NB-45 pass. Each required profile runs on a Docker-free installation and has a tested rollback. | Keep Docker available for unresolved profiles. Defer removal and desktop work. |
| F · Complete the pilot | Installation, restart, isolation and rollback pass on the second Mac. | Keep the prior version and restore its compatible timeline. |

Changing a release path is a separate decision. Require two consecutive successful staging releases per workload, preserve scanning, software bills of materials, approvals, migrations and smoke tests, and rehearse rollback without data loss. No save action deploys or pushes an image.

The original estimates exclude D4 through D8. The new phases cover registry transfers, Compose compatibility, and integration with existing Linux runtimes. A custom hypervisor, a general-purpose Dockerfile frontend, and commercial distribution remain outside scope. Keep static packaging restricted to trusted, immutable inputs until memory limits, path races and case collisions are covered.

## G · Follow-up experiments after the pilot

Keep the current delivery order and rollout decisions. Use the [NB-21 comparisons](#nb-21--verify-coverage-and-speed-before-desktop-work) as the baseline. Change one factor per experiment. Record which stages NativeBuild runs and which still use the project commands. Report the time until the next phase can start and the total through teardown. Overlapping stage times do not add up to elapsed time.

### NB-46 · Reduce waits between checks in one checkout

- [x] **Reproduce.** [Three separately approved checks](benchmarks.md#concurrent-application-checks) on one snapshot reproduced the exclusive worktree conflict between lint and Vitest in both directions. The [benchmark](measurement-template.md#compare-concurrent-application-checks) separates admission, blocking, execution and cleanup. Moving lint to a linked checkout with the same repository limits removed the conflict.
- [x] **Test the trusted workflow.** [One approval](../README.md#check-a-trusted-app-before-building) covers a private type check alongside sequential lint and Vitest in a locked checkout. [Regression checks](../tests/check_preflight.py) cover stale approvals, failing prerequisites, stop, concurrent edits, recovery and serial fallback. Static scheduling accounts for both slots. Adaptive scheduling retains serial execution.
- [x] **Extend isolation for plain preflight.** The trusted route separates temporary homes, generated types, compiler state and test reports. [Preflight](../README.md#check-a-trusted-app-before-building) rechecks both declarations before saving compiler state and validates reports against the original private directory. [Plain Vitest 4.1.12](benchmarks.md#preflight-without-vitest-result-writes) now leaves result history untouched. Twelve passing edits showed no consistent timing change.
- [ ] **Before broadening eligibility.** Configured Vitest can still create result and loader files. Project code can write to the checkout and installed dependencies. Require separate writable caches and output validation for any additional eligible route. Keep checks with unknown access on the isolated routes.
- [x] **Measure compiler feedback.** The [failure and repair benchmark](measurement-template.md#time-a-compiler-failure-and-repair) measures the first TS2322 and command completion separately and verifies that a failure preserves the last good compiler state.
- [x] **Measure the whole application.** [Six paired rounds on the isolated quick app](benchmarks.md#lint-and-database-verification-after-a-type-error) measured the first TypeScript error, PostgreSQL dispatch and total time through production build and cleanup. Lint finished sooner on nine of twelve successful builds. Database dispatch also moved earlier on seven of those nine. Keep the results specific to this fixture.

### NB-47 · Reuse idle live-test capacity

- [x] **Reproduce offline.** The [SQLite fixture](../tests/live_groups.mjs) gives one worker a state-changing scenario and the others nine uneven groups. Each worker records the time from its own finish until the slowest worker finishes.
- [x] **Test the split.** The [planner](../tests/live_groups.test.mjs) charges the scenario and clean restart before assigning that worker more files. The fixture checks the committed row and marker, starts a fresh store, preserves dependency order and verifies exact coverage after all workers exit. Missing history reproduces the fixed split.
- [x] **Measure the fixture.** [Six alternating pairs per worker count](benchmarks.md#reusing-the-scenario-worker) reduced paired median process wall time by 36.1% with two workers and 38.6% with four. The [driver](measurement-template.md#compare-live-test-groups) separates startup, individual idle time, restart, serial checks and cleanup.
- [x] **Replay project timings.** The [offline comparison](benchmarks.md#replaying-project-live-test-timings) scored the original split, rebalancing alone and rebalancing with reuse on later timings. One four-worker pair matched all 533 assertions. The other three comparisons had coverage changes. On the matched pair, the 22-file handoff would need to finish in under 64.12 seconds to improve on rebalancing alone.
- [x] **Offer ordinary worker rebalancing.** [The opt-in CLI](../README.md#rebalance-live-test-files) preserves the scenario worker and serial order. Its returned assignments matched [all four replays](benchmarks.md#opt-in-cli-rebalancing) and ran on disposable SQLite workers. The two-worker control kept the original split. No existing project runner changes automatically.
- [x] **Check project worker selections and offline execution.** [Vitest discovery](measurement-template.md#check-vitest-worker-selections) matched the original and proposed assignments across all 106 live files. In a separate [32-file unit comparison](benchmarks.md#vitest-worker-selection-and-execution), all 1,320 assertions matched. The CLI won three of six pairs against the project's timing-aware planner. Keep rebalancing optional.
- [x] **Measure database replacement.** The [PostgreSQL fixture](measurement-template.md#compare-postgresql-worker-handoffs) verifies the committed change and checks a new database before assigning more files. [Two comparisons](benchmarks.md#postgresql-worker-handoffs) showed that a faster reset can shift time into shutdown. Ordinary rebalancing remains opt-in.
- [x] **Measure the project handoff before enabling reuse.** The [live rehearsal](benchmarks.md#live-application-worker-handoff) matched all 535 assertions in 106 files. Original, ordinary rebalancing and clean reuse took 632.26, 418.09 and 630.78 seconds through teardown. The replacement passed 87 assertions after a 6.47-second reset but finished last. Keep reuse disabled. The history includes the incomplete runs and an unresolved assertion failure on an ordinary worker.

### NB-48 · Compare PostgreSQL on macOS and in Docker

- [x] **Compare.** The [offline driver](measurement-template.md#compare-postgresql-on-macos-and-in-docker) runs the [NB-10 service](#nb-10--run-migrations-against-disposable-postgresql) and ARM64 Docker on the same Mac. Both used PostgreSQL 18.7, matching settings and extensions, four workers and the same SQL cases.
- [x] **Test.** The [shared workload](../tests/postgres_comparison.mjs) verified readiness, migration, template persistence across a restart, per-worker isolation and committed results. Each trial verified removal of its own resources. Projects that require container-specific behavior keep their existing route.
- [x] **Measure.** [Four matched pairs](benchmarks.md#postgresql-on-macos-and-in-docker) measured each stage through cleanup, including separate database, VM and command samples. The native workflow won four pairs overall. Docker won three SQL phases. The results apply to the offline fixture with a fresh container and one exec per connection.

## H · NativeBuild agent integration

Follow the [phased build plan](agent-integration.md#delivery-order) to let coding agents discover and run supported checks during an edit. Start from the available CLI. Keep the existing engine priorities, scheduler defaults, and release criteria.

- [ ] **H1 · NB-49 and NB-50.** [Catalog commands and detect missing coverage in CI](agent-integration.md#h1--make-coverage-measurable). The [review candidates](benchmarks.md#agent-route-coverage-in-a-clean-checkout) passed the local coverage rehearsal. The [follow-up](benchmarks.md#agent-schema-checks-and-read-only-timeline-discovery) tested read-only history and the first 11 discovery bindings with synthetic schemas. Startup against committed main, operator review and the hosted check remain open.
- [ ] **H2 · NB-51 and NB-52.** [Pilot the CLI skill and local MCP discovery](agent-integration.md#h2--deliver-a-useful-first-pilot). The [local review candidates](benchmarks.md#agent-skill-and-local-mcp-discovery) passed the cart repair and verified 11 routes against four read-only tools. Request latency and context passed. Direct CLI startup exceeded the pilot limit against H1 and committed main. Keep promotion open pending the baseline review, hosted job and integration. MCP execution starts in NB-53.
- [ ] **H3 · NB-53 through NB-55.** [Run approved tasks, reuse warm hosts or isolated test workspaces, and watch edits](agent-integration.md#h3--run-checks-during-an-edit). The [NB-53 local candidate](benchmarks.md#reviewed-project-runs-over-mcp) passed host approval, cancellation, retry and live project checks. The [H3 candidate](benchmarks.md#agent-sessions-and-watches-over-mcp) adds all 11 session modes and approved watches. It passed the inspection, context and idle limits, and the workflow limit in two of three trials. The session limit was missed, also by the direct CLI compared with itself. That limit, hosted CI and operator review remain open.
- [ ] **H4 · NB-56 through NB-58 and NB-63 through NB-69.** [Cover the remaining CLI operations](agent-integration.md#h4--cover-the-rest-of-the-cli). Follow the [route allocation](agent-integration.md#allocate-the-pending-routes).
  - [ ] **NB-56, NB-57, NB-58, and NB-63.** Cover queue controls, images, benchmarks, and [advisory live-test planning](agent-integration.md#nb-63--suggest-a-live-test-split). The [H4 candidate](benchmarks.md#queue-controls-benchmarks-and-previews-over-mcp) covers NB-56, NB-58 and NB-63 locally. The [NB-57 candidate](benchmarks.md#local-images-over-mcp) covers native image builds. Its [Apple Container trial](benchmarks.md#apple-container-builds-over-mcp) passed. Docker and BuildKit still need an authorized trial, and the native image build needs a repeat of its p95 check.
  - [ ] **NB-64 through NB-66.** Manage [container services](agent-integration.md#nb-64--run-a-container-or-manage-a-service), endpoints, logs, guest commands, and [persistent volumes](agent-integration.md#nb-66--protect-persistent-data). The [local candidate](benchmarks.md#containers-volumes-and-stacks-over-mcp) maps every route. It passes against a simulated runtime and in a [live local check](benchmarks.md#live-containers-volumes-and-stacks-over-mcp). Defer [live networking qualification](agent-integration.md#nb-65--resolve-services-and-inspect-a-guest) with NB-39. Local packaging can proceed without it.
  - [ ] **NB-67 through NB-69.** NB-67 has a [local candidate](benchmarks.md#queue-controls-benchmarks-and-previews-over-mcp). NB-68 and NB-69 have a [candidate](benchmarks.md#containers-volumes-and-stacks-over-mcp) that also passed a [live local check](benchmarks.md#live-containers-volumes-and-stacks-over-mcp). Preview Compose, start and stop stacks, and [recover interrupted replacements](agent-integration.md#nb-69--replace-one-service-and-recover-after-interruption).
- [ ] **H5 · NB-59 through NB-61.** [Package the entry skill and ten focused skills](agent-integration.md#h5--install-the-integration-once). Qualify installation, permissions, and removal per client. The [NB-59 skills](agent-integration.md#nb-59--choose-the-right-workflow) have a local candidate without model trials. The [installer](../README.md#install-for-a-coding-client) passed file-level trials with Claude Code and Codex. Cursor and OpenCode are untried.
- [ ] **H6 · NB-62.** [Prove CLI coverage, resource use, and rollback](agent-integration.md#h6--prove-coverage-and-recovery). Exercise the [recovery matrix](agent-integration.md#recovery-matrix) before release. A [local gate](agent-integration.md#nb-62--qualify-a-release-candidate) reports the evidence. Live evidence is still missing.
