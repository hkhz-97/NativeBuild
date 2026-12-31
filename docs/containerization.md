# Containerization and Docker retirement

**Phases D4–D8 · Work before the desktop UI**

The goal is to take a supported project from checkout to a running stack, a complete test suite, and a verified OCI image on a clean Apple Silicon Mac with Docker absent. The same project must be able to publish that image to an approved registry and verify it in Linux CI. Keep native execution available for fast local feedback. Use Linux containers when a service, production image, or required check needs Linux.

The [offline inventory](../README.md#inspect-container-dependencies-offline) reports likely dependencies and blockers. The [current image pipeline](../README.md#build-a-linux-image) plans builds and verifies OCI output. Live ARM64 fixture builds cover [Docker](measurement-template.md#linux-images) and [Apple Container and standalone BuildKit](benchmarks.md#docker-free-image-exports). Both fixtures ran on the [one-shot Apple runtime](../README.md#run-a-verified-image-on-apple-silicon). The [service controls](../README.md#manage-an-apple-container-service) also recovered an isolated guest after controller interruption. [Checkout networking](../README.md#connect-services-in-one-checkout) and [persistent storage](../README.md#keep-service-data-across-restarts) have offline coverage. The [Compose preview](../README.md#preview-a-compose-stack-offline) resolves a selected stack offline. The [local stack commands](../README.md#start-and-stop-a-local-stack) have simulator coverage for digest-pinned images. Live qualification and registry transfers remain open. Migration remains unverified.

## Delivery order

Use NB-34 through NB-45 as the suggested landing order. The prerequisite column defines the dependency graph. After NB-34, Compose planning can proceed alongside image work. After NB-35, registry work can proceed alongside the runtime. After NB-37, NB-38 adds the scheduler reservations used by port publication and volume attachment. Keep the current D2 and D3 priorities in the [roadmap](roadmap.md).

| Phase | Change | Requires | Main files or proposed modules |
| --- | --- | --- | --- |
| D4 | NB-34 · Inventory and execution plan | NB-12 | `src/detect.rs`, `src/image/plan.rs`, `tests/image_reference.py` |
| D4 | NB-35 · Docker-independent builds | NB-34, NB-13 worker adapters | `src/image/{apple,buildkit,verify}.rs`, `tests/measure_images.py` |
| D5 | NB-36 · Run a verified image | NB-35, NB-14 fixture checks | `src/runtime/{mod,apple}.rs`, `src/image/runtime.rs`, `tests/check_container_run.py` |
| D5 | NB-37 · Manage a service | NB-36, NB-30 | `src/runtime/{lifecycle,store}.rs`, `src/timeline.rs`, `tests/check_service.py` |
| D5 | NB-38 · Schedule mixed work | NB-37, NB-31 | `src/core/queue/service.rs`, `src/runtime/lifecycle.rs`, `tests/check_service_scheduler.py`, `tests/measure_service_scheduler.py` |
| D6 | NB-39 · Networks and discovery | NB-37, NB-38 | `src/runtime/network.rs`, `src/runtime/lifecycle/attachment.rs`, `tests/check_network_offline.py` |
| D6 | NB-40 · Volumes and databases | NB-37, NB-38 | `src/runtime/volume.rs`, `src/runtime/volume/`, `tests/check_volume_offline.py`, `tests/measure_volume.py` |
| D7 | NB-41 · Read Compose files | NB-34 | `src/compose/`, `fixtures/compose/`, `tests/check_compose_offline.py`, `tests/measure_compose.py` |
| D7 | NB-42 · Start, update and stop stacks | NB-38, NB-40, NB-41, plus NB-39 for networked stacks | `src/compose/{stack,reconcile}.rs`, `src/runtime/lifecycle/stack.rs`, `src/runtime/lifecycle/stack/replace.rs`, `tests/check_stack_*.py` |
| D8 | NB-43 · Registry transfers | NB-35 | `src/image/registry.rs`, `tests/registry.py` |
| D8 | NB-44 · Linux CI and release parity | NB-42, NB-43, NB-32 | `tests/phase_d.py`, `tests/ci/`, `docs/measurement-template.md` |
| D8 | NB-45 · Migrate and retire Docker | NB-44, NB-33 | `tests/migration/`, `docs/installation.md`, `README.md` |

Use one reviewable change per row. Start from the current main branch once its prerequisites are available. Review command syntax, defaults, approvals, and destructive actions with the operator before merging any change to those interactions. Keep each box open until the corresponding evidence exists.

The early runtime checks use disposable fixtures and local images. NB-38 accounts for service claims. Keep live qualification separate from concurrent project work. NB-41 can parse pull policies before NB-43 lands. Until then, NB-42 must stop during planning if a stack needs a registry transfer. NB-44 tests the combined path.

## Execution and ownership

| Route | Use it for | Required evidence |
| --- | --- | --- |
| Native process | Local lint, type checks, tests, builds, and supported disposable databases | Exact approved inputs, tool versions, test identities, outputs, and cleanup |
| Linux image builder | Dockerfile stages, Linux dependencies, and target images | Approved worker, platform, stage, context hash, and verified OCI manifest |
| Linux container | Running a service, testing an image, or reproducing a Linux workflow | Exact digest, platform, runtime identity, mounts, ports, resource limits, and health |

Keep Dockerfile and Compose files as input formats. A migrated profile must work without Docker Desktop, Docker Engine, the Docker CLI, Buildx, the Compose CLI, a Docker socket, and Docker credential helpers. A required script that calls Docker, including a test framework that expects its API, blocks migration until an equivalent route is proven. Preserve the existing command for profiles still in migration. Never silently change the approved route.

Start with [Apple Container](https://github.com/apple/container) for local Linux containers on supported Apple Silicon systems. Budget for its Linux VMs. Evaluate [standalone BuildKit](https://github.com/moby/buildkit) as an optional builder on an independent Linux worker. It needs a separately provisioned worker and does not provide the service lifecycle. Record versions and capabilities against the [upstream references](upstream.md#apple-container-and-buildkit-exports). Keep the runtime adapter replaceable. Building a hypervisor, a Docker Engine API clone, or a new Dockerfile frontend is outside these phases.

The planner owns the requested state. The runtime adapter observes actual state. The existing [scheduler](intelligent-task-scheduler.md) owns admission. The timeline links request and run IDs to project, checkout, service, generation, runtime instance ID, and verified digest. Reconcile those identities before taking over a surviving service. Keep secrets out of the timeline, command arguments, inspection output, and shared caches.

## D4 · Build images without Docker

### NB-34 · Explain every dependency

Run `nativebuild inspect PROJECT --containers` for a read-only JSON report. Each detected task lists a proposed route (`native`, `linux_builder`, `linux_container` or `unknown`) and blockers. A route is a suggestion even when the blocker list is empty. A detected Docker dependency or an explicit Docker worker sets `docker_free` to `false`. Otherwise the value is `null`. Only live migration evidence can establish independence.

The [scanner](../src/detect/containers.rs) uses literal hints. It does not expand variables, resolve Compose merges, parse every shell or CI dialect, or contact registries to determine whether images are private. It omits command bodies and host bind sources. Dynamic expressions, excluded inputs and unsupported scripts can leave dependencies unresolved. Use NB-41 for the future effective Compose plan.

The fingerprint covers the project and scanned paths, modes and file bytes. The scanner skips local state, credentials and generated inputs, with limited exceptions for direct build recipes. It rejects links in scanned inputs, ambiguous paths and out-of-context literal references it recognizes. Limits are 64 directory levels, 100,000 entries, 512 MiB of input, 128 MiB of text and 4,096 tasks. Files over 4 MiB contribute to the fingerprint without text analysis.

Optionally select one `--worker apple|buildkit|docker`. The report records whether the CLI is present and an identity derived from its canonical path and file metadata. It never runs the CLI. Repeat the command with `--check-plan SHA256` to compare against the earlier `plan_digest`. A mismatch exits with code 1. The digest covers this limited report, including worker choice. Build approval still requires a separate context and platform review.

- [x] Inventory Dockerfiles, targets, Compose services, scripts, CI steps, SDK and socket use, platform requirements, image references, mounts, ports and persistent data. Flag unresolved access, dynamic values and unreviewed dependencies.
- [x] **Unit and CLI checks** — Cover invalid paths, ambiguous providers, worker and configuration changes since review, and interpolated values. See the [scanner tests](../src/detect/containers/tests.rs) and [CLI tests](../tests/images.rs).
- [x] **Live offline checks** — Inspect both fixtures and a Docker-dependent script with network access and child processes denied. Verify that the script blocks migration and no state or tool markers appear.
- [x] **Measurement** — [Repeat the NB-12 probe and time the inventory](measurement-template.md#offline-container-inventory) on 10,000 files. Investigate a median above 2 seconds or any network traffic.

### NB-35 · Export a verified OCI image

- [x] Exercise the Apple adapter on a real Mac and the standalone buildctl adapter against an approved worker without using a Docker daemon. Probe each separately. Bind approval to the provider, endpoint, platform, build target, cache policy and immutable inputs.
- [ ] Verify cache isolation across separate trust domains. The two local builders exercised one user's trusted fixtures.
- [x] **Unit** — [Worker checks](../tests/images.rs) and [OCI verification](../src/image/verify.rs) reject missing workers, wrong platforms, corrupt layers and unexpected manifests. Tests cover cancellation, Apple home changes and same-size edits that preserve modification time.
- [x] **Offline comparison tools** — [Replay both fixtures](measurement-template.md#apple-container-and-standalone-buildkit) with simulated workers. Check the user, entrypoint, target, selected asset hashes, permissions, architecture and required data link. Keep live qualification separate.
- [x] **Live** — [Both builders exported both fixtures](benchmarks.md#docker-free-image-exports) warm, after edits, with base resolution requested and without build cache. Independently inspect the [OCI layout](https://github.com/opencontainers/image-spec/blob/main/image-layout.md), launch settings, selected file bytes and permissions, assets and architecture. All eight uncached pairs differed in manifest digest.
- [x] **Cancel** — Signal the client after the dependency installation step appears on each builder and fixture. Require the cancellation diagnostic, no staging residue, no published image and no temporary Apple tag.
- [ ] **Cold** — Repeat on clean workers. Separate VM startup, readiness and guest resources from the foreground client. Investigate the uncached configuration and manifest differences.
- [ ] **Measure** — Extend the [paired comparison](../tests/measure_images.py) to at least 20 warm pairs and five pairs per other scenario. Repeat the two single-pair SQLite pull results above 5% overhead with balanced order. The [Apple worker](benchmarks.md#verified-image-builds-with-apple-container) meets these sample sizes and the 5% limit. [BuildKit](benchmarks.md#verified-image-builds-with-docker-and-buildkit) meets the limit. Docker does not, and its `preserved` scenario has no direct timing. Keep recording cache misses and transfers.

## D5 · Run and schedule containers

### NB-36 · Boot the exact verified image

- [x] Add [one-shot Apple execution](../README.md#run-a-verified-image-on-apple-silicon) with offline review, import, create, inspect, attached start, wait, cancellation and ownership checks before removal. Preserve `nativebuild run PROJECT TASK`.
- [x] **Unit** — Reject stale CLI approval, an incompatible target, a changed image and unsupported isolation. The [offline replay](../tests/check_runtime_offline.py) also exercises cancellation and foreign resources.
- [x] **Live** — The [fixture checks](../tests/check_container_run.py) booted both verified images without invoking Docker. Both guests proved non-root execution, read-only root, writable temporary storage and loopback-only networking. All six damaged variants failed as expected.
- [ ] **Measure** — Extend the [initial paired measurements](benchmarks.md#verified-container-runs) to at least 20 warm pairs. Investigate p95 overhead above 10%. The [20 pairs](benchmarks.md#twenty-paired-container-runs) stay below that. Separate cold VM startup and guest resource usage. Confirm behavior on a clean host with Docker absent.

### NB-37 · Manage long-lived services

- [x] Add checkout-scoped [service commands](../README.md#manage-an-apple-container-service) under `container` and preserve `stop RUN_ID`. Record starting, healthy, unhealthy, stopping, stopped and unknown states. Return child exit codes, require explicit execution approval including stdin mode and bound log retrieval. NativeBuild retains no guest log history.
- [x] **Unit** — [Offline replay](../tests/check_service_offline.py) covers duplicate starts, stale identities, interrupted import and deletion, redaction, concurrent stops and interactive execution. Ambiguous inventories and foreign resources block removal.
- [x] **Live** — [Two isolated services](benchmarks.md#apple-service-recovery) passed reconnection, logs, approved probes, restart and repeated stop checks. Killing the controller mid-start left the original instance recoverable. Removing it preserved the other guest and its boot identity.
- [x] **Measure** — Extend the [short rehearsal](measurement-template.md#verify-apple-service-recovery) to [100 cycles](benchmarks.md#live-containers-volumes-and-stacks-over-mcp). Require zero leaked instances, identities or ports. Investigate p95 stop acknowledgement above 2 seconds. Measure graceful shutdown separately.

### NB-38 · Share the scheduler with native jobs

- [x] Reserve [startup work and service resources](intelligent-task-scheduler.md#service-reservations) separately. Release the worker slot after readiness. Keep CPU, RAM and approved resource keys across CLI exit until shutdown is confirmed. Count a shared VM once. Reject an impossible combined startup and VM budget before import.
- [x] **Offline** — [Service tests](../tests/check_service_scheduler.py) cover single-slot parent verification, two checkouts, paused admission, priority changes, cancellation and stale controllers. [Budget tests](../src/core/queue/service.rs) cover shared VM accounting, fairness and missing telemetry.
- [x] [Check the aggregate budget](intelligent-task-scheduler.md#service-reservations) of the selected stack before any member starts. Per-service admission still accounts for active reservations and pressure.
- [ ] **Live** — Start PostgreSQL, run a native type check and a Linux build, and queue a full suite. Cancel a dependent, restart the CLI, and confirm the database remains available to other owners. Verify that cleanup releases every claim.
- [ ] **Measure** — Repeat the [scheduler matrix](intelligent-task-scheduler.md#experiment-matrix) with services running for 60 minutes. Apply the NB-33 hard budgets and investigate an interactive p95 regression above 5% against matched static runs.

## D6 · Connect and persist services

### NB-39 · Isolate networks and resolve service names

**Deferred for the [current phase](roadmap.md#delivery-plan).** The remaining DNS and networking checks apply when qualifying networked stacks. They do not block local build or test work. Existing runtime isolation and approval rules still apply.

- [x] Request one [host-only network per checkout](../README.md#connect-services-in-one-checkout). Include aliases and loopback TCP mappings in the service approval. Resolve healthy services by name or alias using the current runtime attachment. Return the approved host endpoint for native clients. Reject wider exposure. Any future wider binding requires explicit approval.
- [x] **Offline**. [Check conflicts, concurrent port allocation and release, drift and partial startup](measurement-template.md#verify-checkout-networking). Preserve stopped peers and refuse to replace a missing shared network.
- [x] **Offline** — [Exercise an application DNS resolver](measurement-template.md#test-application-dns-offline) over loopback and simulate its stack lifecycle. Keep the system DNS test independent. An incorrect database result must stop the rehearsal before migration.
- [x] **Live** — Boot two stacks that both use `db`. Check service-to-service DNS and a native health probe. Deny cross-project connections. Restart one database and verify discovery and cleanup. Record explicit application DNS and system lookups separately. [Both checks pass](benchmarks.md#service-names-in-guests) with a hosts file. DNS queries to the network gateway [still fail](benchmarks.md#guest-dns-on-a-host-only-network).
- [ ] **Measure** — [100 lookups and HTTP probes](benchmarks.md#service-names-in-guests) reached the right guest. The direct runtime resolves no names on this network, so its lookup time cannot be compared. Compare 100 DNS lookups and HTTP probes with the direct runtime. Investigate p95 overhead above 10%. Require zero incorrect destinations or remaining port listeners after teardown.

### NB-40 · Preserve data across restarts

- [x] Distinguish disposable data, [NativeBuild named volumes and read-only source mounts](../README.md#keep-service-data-across-restarts). Bind approval to the directory identities and access modes. Preserve volumes on service removal. Require separate content-bound approval for permanent deletion.
- [x] **Offline**. [Storage tests](measurement-template.md#verify-service-storage) cover path escapes, replaced directories, writable source settings, PostgreSQL version mismatches, foreign state and interrupted restore. Real SQLite checks include migration rollback.
- [x] **Local SQLite timing**. [Compare detached backup and restore](benchmarks.md#sqlite-volume-backup-and-restore) with the SQLite CLI. Both medians were within 3% after optimizing large-file copies and verification.
- [x] Confirm UID 1000 can write to the managed directory and cannot change a writable host fixture through the read-only mount. Check a fresh start and restart on Apple Container. The [live MCP check](../tests/agent/check_live.py) covers this with SQLite.
- [x] **Live** — [Checked with two services](benchmarks.md#live-containers-volumes-and-stacks-over-mcp). Write SQLite and PostgreSQL records, restart the stack, and compare rows, schema, and migration history. Restore a backup into fresh volumes and run the same assertions. A failed migration must leave the original data recoverable.
- [ ] **Measure** — Compare import and restore time on a fixed dataset with direct database tools. Investigate median overhead above 10%. Record disk growth and require zero lost records or leaked test volumes. [PostgreSQL backup and restore](benchmarks.md#postgresql-volume-backup-and-restore) are faster than a plain file copy. `pg_basebackup`, `pg_dump` and imports remain unmeasured.

## D7 · Run existing Compose projects

### NB-41 · Preview the effective stack

- [x] [Preview a stack offline](../README.md#preview-a-compose-stack-offline) with `nativebuild compose plan`. Resolve selected files, overrides, profiles and variables into a deterministic graph. Show required approvals and missing capabilities.
- [x] **Unit** — The [parser and model tests](../src/compose/) and [CLI cases](../tests/check_compose_offline.py) cover cycles, variable resolution, conflicting overrides, unsafe paths, redaction and unknown fields. Blockers carry a relative file, service where applicable, field and reason code.
- [ ] **Live** — Compare the normalized graph with `docker compose config` on a separate reference host using synthetic values. The [comparison on one Mac](benchmarks.md#compose-settings-compared-with-docker-compose) found no difference. Replay the saved expectations on the clean Mac with Docker absent. Require identical effective settings for each supported field.
- [x] **Measure** — The [100-service preview](benchmarks.md#offline-compose-preview) finished below 500 ms at warm p95 with network access, child processes and file writes denied.

#### Compose preview compatibility v1

`compatible` describes the selected graph. `executable` is always false. A passing preview only checks the supported syntax, local inputs and relationships. It cannot verify an image, confirm a Dockerfile stage exists, test readiness, reserve a port or grant execution approval. See [upstream behavior](upstream.md#compose-preview) and the [reference procedure](measurement-template.md#verify-the-offline-compose-preview).

| Feature | Passing example | Rejection example |
| --- | --- | --- |
| Files and overrides | [Base](../fixtures/compose/compose.yaml) plus [override](../fixtures/compose/compose.override.yaml) | Parent paths, symlinks, hard-linked files or a FIFO |
| YAML | One mapping per file, explicit keys | Duplicate keys, anchors, aliases, merge keys, tags or multiple documents |
| Interpolation | Shell over ordered `--env-file` inputs, `${PORT:-8080}` | Missing required variable, interpolation in a public dependency name |
| Profiles and targets | `--profile tools` or `--service migrate` with dependencies | Unknown service or dependency in a disabled profile |
| Image | `example/database:16` | `Invalid Image` |
| Build | Local `./app`, `Dockerfile` and stage `preview` | Remote context, `../escape` recipe, invalid stage name, secrets or SSH |
| Platform and pull policy | `linux/arm64` with `missing`, `always`, `never` for images, `build` for local builds | `windows/amd64` or `every_12h` |
| Command and entrypoint | Replace each string or argument vector, clear with an empty list | A command mapping or a non-string argument |
| User and working directory | `1000` or `1000:1000`, `/app` | `0:0` or a relative guest directory |
| Environment | Service `environment` over ordered `env_file` values | Nested value, missing file or `../outside.env` |
| Dependencies | `service_started`, `service_healthy`, `service_completed_successfully` | Cycle, disabled required health check, optional dependency or restart on a migration |
| Health | `CMD` with `5s` interval and 5 retries | Unknown probe form or simultaneous disable and test |
| Restart | `no` or `on-failure:3` with a limit of 1–10 | `always` or an unbounded retry policy |
| Networks and aliases | Project network, `internal: true` and alias `storage` | Undefined or external network, invalid alias or name collision |
| Ports | `127.0.0.1:18080:8080` or equivalent long form, TCP ports 2–65535. Without an address, `18080:8080` also means `127.0.0.1` | Wildcard address, UDP, host collision or repeated guest port |
| Volumes | Declared `records:/data` or anonymous `/cache` | Undeclared name, external driver or duplicate target in one file |
| Bind mounts | Existing `./app:/source:ro` | Write access, hidden path, socket or link outside the checkout |
| Temporary storage | `tmpfs: [/tmp]` | Relative target or collision with a volume |
| Isolation | Omit host access settings | [Privileged mode, host networking, SSH or socket mount](../fixtures/compose/blocked.yaml) |

Interpolation runs before each file merges. Keys and names stay literal. Mounts merge by guest target, equivalent ports coalesce, and later command, entrypoint and health test values replace earlier ones. Selection follows dependencies and breaks ties by service name. Services and aliases must pass the runtime's [DNS label checks](../src/runtime/network.rs). A cycle clears the order and reports only edges inside the cycle.

Syntax and interpolation errors block the whole input, even in disabled profiles. `inactive_blockers` lists issues found while reading unselected services. The planner skips their environment files and runtime-specific validation. Enable the profile to check it fully. Unsupported fields on selected services and top-level resources block the preview.

The planner accepts up to 32 Compose files, 32 project environment files and 1,024 services. Input limits include 2 MiB per file, 8 MiB read across files, 4 MiB of expanded text per file and 16 MiB across the plan. Repeated reads and failed parses consume the budget. The planner also limits nesting, input events and file lookups.

### NB-42 · Reconcile a stack

- [x] Add [`nativebuild up` and `nativebuild down`](../README.md#start-and-stop-a-local-stack) with separate review digests. Select the checkout, files, profiles and services. Resolve local image inputs, check the selected budget, wait for readiness or verified job completion and tear down in reverse dependency order. Repeated `up` preserves unchanged healthy services.
- [x] **Offline** — [Coordinator tests](../src/compose/reconcile.rs) cover bounded parallel dispatch, readiness, retry limits, cancellation and interrupted teardown. [Service tests](../tests/check_stack_offline.py) and [job tests](../tests/check_stack_jobs.py) cover failures, profile changes, ownership, persistent data and migration replay.
- [x] **Offline** — [Replace one changed service](../README.md#replace-one-stack-service) with explicit approval. Block dependents, jobs and writable managed volumes. Verify failed readiness, restoration, interrupted cleanup and the remaining scheduler claims.
- [x] **Offline** — [Start independent services concurrently](../README.md#start-independent-services-together). [Simulator tests](../tests/check_stack_parallel.py) require overlapping start calls, distinct scheduler admissions, dependency readiness, cancellation and rollback. Validate actual guest overlap during live qualification.
- [x] **Live rehearsal** — [Test a disposable Apple stack](measurement-template.md#rehearse-a-disposable-apple-stack). The [address-based run](benchmarks.md#disposable-apple-stack) verified PostgreSQL, one migration, API and web responses, `ps`, a log tail, `exec`, unchanged `up`, web replacement and repeated `down`. Guest DNS failed independently.
- [ ] **Live qualification** — Demonstrate overlapping boot operations. Follow logs, run the complete suite, and compare readiness, failures, exit codes and remaining resources against the reference stack. Track the guest DNS failure separately under [NB-39](#nb-39--isolate-networks-and-resolve-service-names).
- [ ] **Measure** — Compare cold startup, warm startup, an unchanged restart, one edited service, and teardown with Docker Compose on equivalent hardware. Investigate a median slowdown above 5%. An unchanged `up` must recreate zero services. The [comparison](benchmarks.md#a-small-stack-on-apple-container-and-docker-compose) recreated nothing but was slower than Docker Compose in every step, also after [faster image checks and imports](benchmarks.md#faster-image-checks-and-imports) and [faster repeated starts](benchmarks.md#repeated-starts-and-stops-without-image-checks).

#### Stack execution limits

The [first execution path](../src/compose/stack.rs) accepts local, verified `linux/arm64` layouts, `pull_policy: never` and the internal default network. Each service runs its image command as `1000:1000`. Optional settings include service aliases, loopback TCP publication, `/tmp` or `/data` temporary storage, a managed volume at `/data` and a read-only checkout directory at `/source`. Pre-create named volumes and declare their formats. Two selected services cannot use the same managed volume. NativeBuild applies the fixed runtime limits shown in the review.

`service_started` requires a running guest. `service_healthy` requires an explicit Node HTTP probe. `service_completed_successfully` requires an explicit one-shot job. Arbitrary probes, environment injection, command overrides, build requests and automatic restarts remain blocked. The coordinator can limit retries, but the Apple adapter never retries a failed job or emulates an ongoing Compose restart policy.

[Parallel startup](../src/runtime/lifecycle/stack/parallel.rs) uses one scheduler admission per service. Workers can stage separate private image copies, boot guests and wait for readiness concurrently. Network ownership, image import and guest creation remain serialized. Concurrent readers and writers share the checkout file lock and synchronize registry snapshots and updates. Workers release the checkout lock when the last active start finishes. Queued work holds no registry lock. A failed worker signals its siblings before releasing its permit. Rollback begins after all workers return.

The [runtime adapter](../src/runtime/lifecycle/stack.rs) binds membership to the checkout, ordered file selection, service approval, role and dependencies. A separate attempt identifier limits rollback to newly created resources. A dispatched migration leaves a record until an explicitly approved `down`. This prevents a lost response or a later service failure from silently replaying the job. Inspect the database before clearing an uncertain outcome. Teardown retains named volume data. It requires the matching configuration and local inputs.

The [replacement controller](../src/runtime/lifecycle/stack/replace.rs) records the active service and recovery stage in one atomic registry write. During `preparing` the old guest owns the name. [Apple reserves aliases even when a guest stops](upstream.md#apple-container-networking). After a verified stop, `releasing` permits deletion of that guest while retaining its image. During `testing` the candidate may start. If readiness fails, recovery releases the candidate's aliases before `restoring` the previous service. Recovery can recreate the guest only when the journal authorizes it. Older journals retain their original limits. Temporary data is lost.

Only a final readiness check permits `retiring`. Recovery then verifies the committed candidate, reconciles its claim, removes obsolete resources and reports a stopped or unhealthy guest even when cleanup succeeds. An unverifiable identity blocks cleanup.

## D8 · Publish, verify, and migrate

### NB-43 · Transfer images by digest

**28 December 2026 · Local candidate.** Both commands pass [nine checks](../tests/check_registry.py) against a disposable local registry with injected faults. They run on the host only and have no MCP tool. A guest also [booted the exact digest](benchmarks.md#registry-boot-image-latency-sessions-and-desktop-idle-use) pulled from a disposable registry. On localhost a pull of 80 MiB took 62% to 76% longer than `crane`, and a push about 3.5 times as long. That is mostly verification. A public registry and a real keychain item are untested.

- [x] Add `nativebuild pull` and `nativebuild push` using the [OCI Distribution Specification](https://github.com/opencontainers/distribution-spec/blob/main/spec.md). Resolve tags to digests, verify each transfer, and recheck the remote manifest. Require explicit permission for each publication destination and tag. Use scoped credentials from the platform credential store or CI secret provider.
- [x] **Unit** — Test expired credentials, forbidden destinations, moved tags, interrupted uploads, changed digests, and secret redaction. Keep registry authentication separate from build context and shared caches.
- [x] **Live** — Push to a disposable registry, pull into an empty store, and boot the exact digest. Retry an interrupted upload and reject a mismatched layer. A build, file save, or failed approval must publish nothing.
- [x] **Measure** — Compare transfer time and bytes with a direct OCI client against the same registry. Investigate median overhead above 10%. Require zero repeated blob uploads when the registry confirms that the layers exist.

### NB-44 · Verify Linux CI and release parity

**28 December 2026 · Passed on hosted CI.** The first run finished in 2 min 18 s on ARM64 and 3 min 30 s on AMD64. The [Linux workflow](../.github/workflows/linux-images.yml) runs the Rust tests on native ARM64 and AMD64 workers. It then builds both fixtures with Docker Buildx and with NativeBuild on standalone BuildKit. [`linux_images.py`](../tests/ci/linux_images.py) runs each image, checks that the smoke test detects a wrong architecture and writes a report. [`ci_parity.py`](../tools/ci_parity.py) compares the two reports and applies the rejection rules below. It reports the time difference but does not fail on it.

A local ARM64 rehearsal in disposable Linux containers passed 437 Rust tests and reached parity on both fixtures. It used Podman inside a container, so its times say nothing about hosted speed. AMD64, signing, provenance, scans, promotion and the reference pipeline of a real project remain open.

- [ ] Add a headless workflow for native Linux workers and pin toolchain, base image, and target platform. Use a Docker-independent runtime on each required CI architecture. Retain the current pipeline while comparing results. Keep artifact signing, provenance, scans, software bills of materials, and release approvals.
- [x] **Unit** — Reject missing checks, unsigned required artifacts, mismatched targets, and test reports from a different source or image. Keep platform results separate.
- [ ] **Live** — Run the complete reference workflows on Linux ARM64 and native AMD64 where required. Compare tests, skips, migrations, restarts, routes, assets, and health responses. Inject a known failure. Check that the verified digest is the one promoted in a disposable deployment rehearsal. An emulated run cannot qualify a native target.
- [ ] **Measure** — Compare paired CI times from checkout to verified artifact, including transfer and cleanup. Investigate median regressions above 5%. Require identical coverage and failure detection. Record any unavailable worker as pending.

Changing a production pipeline is a separate decision. Follow the [rollout rules](roadmap.md#rollout-decisions), including two consecutive successful staging releases per workload and a rollback rehearsal. The local Docker retirement test requires no production deployment.

### NB-45 · Prove Docker can be removed

**28 December 2026 · Report only.** `python3 -B tools/migration_report.py PROJECT --draft` prints an empty decision file from the [offline inventory](#nb-34--explain-every-dependency). Fill in the replacement, evidence, prior command, restore point and owner for each task. Then pass the file with `--decisions`. The command fails while a task is unmapped, a decision is stale or a Docker call remains. It cannot check that the evidence is true. A complete map leaves `docker_free` at `null` because only the live rehearsal can prove it. The [tests](../tests/test_migration_report.py) seed each Docker dependency below. Provider removal waits for the rehearsal. An [hour of native mixed work](benchmarks.md#one-hour-of-mixed-work-with-the-static-scheduler) passed with the static scheduler, without a Docker reference or VM.

- [x] Produce a per-project migration report with every required build, service, script, test, platform, image, port, volume, and credential source. Map each dependency to a verified replacement. List unsupported behavior, the prior command, the restore point, and the owner of the migration decision.
- [ ] Once all required profiles qualify, remove Docker provider selection, socket discovery, and Docker-specific setup from the default distribution and CI jobs. Keep the previous release available for rollback. Move Docker comparisons to an isolated reference harness so routine tests can run on a clean installation.
- [ ] **Unit** — Seed references to `docker`, `docker-compose`, Buildx, credential helpers, a remote Docker host, and a mounted engine socket. Each unresolved dependency must fail qualification. Test restore after an interrupted switch.
- [ ] **Live** — Complete the clean-machine rehearsal below for both fixtures and each target profile. Verify an upgrade and a rollback. Require zero Docker invocations, socket connections, hidden remote Docker workers, skipped checks, data loss, and orphaned services. [A partial rehearsal](benchmarks.md#live-checks-with-the-docker-cli-blocked) passed on a Mac that still has Docker installed. It does not replace a clean Mac.
- [ ] **Measure** — Repeat the mixed workload for at least 60 minutes. Investigate median end-to-end or interactive p95 regressions above 5% against the matched reference. Require all scheduler hard budgets, no sustained swap growth, and no active project VMs after the idle cleanup window.

### Clean-machine rehearsal

1. Capture the Docker reference on a separate installation. Save approved inputs, image digests, test results, service behavior, timings, and a verified backup. Keep private project data outside this repository.
2. On a clean Mac, verify the absence of Docker binaries, engine sockets, Docker Desktop, remote Docker contexts, and Docker-specific credentials. Install only the documented NativeBuild prerequisites. Record process and endpoint use throughout the run.
3. Run offline inspection. Run a native edit check with no VM active. Build the Linux images, start the stack, exercise discovery and persistent writes, and run the full suite. Repeat with a failing edit, a broken health check, and a port conflict.
4. Restart the Mac. Reconcile ownership, restore into fresh volumes, and verify data and migrations. Push and pull through the disposable registry. Run the required Linux checks against the verified digest.
5. Shut down the stack twice. Confirm that named data survives, unrelated projects are untouched, and temporary resources disappear. Exercise the prior workflow on the reference installation using a restored copy. Never attach both runtimes to the same writable database.
6. Mark a profile ready only after its complete evidence passes. Keep unresolved profiles on their existing route. Retire the shared Docker dependency only after every required profile passes and the operator approves removal. Never uninstall Docker, remove its data, or switch CI automatically.

## Measurement and acceptance

Use the [paired comparison protocol](intelligent-task-scheduler.md#how-to-compare). Measure the previous main revision first for existing operations. For new operations, record the direct runtime or Docker reference first, then alternate order. Use the same hardware, platform, source, dependencies, worker limits, data, and cache state. Keep native, container, and mixed workflows separate. Compare direct npm only for work it performs.

- Use at least five independent pairs per long scenario and 20 warm pairs before reporting a distribution. Separate cold, warm, edited, and failed runs. Include preparation, startup, readiness, queueing, work, verification, publication, and cleanup. Record time to first useful feedback, total wall time, p95, and throughput.
- Sample at a documented interval, initially 100 ms. Report **low, median, and peak CPU and resident RAM** with sample counts for the foreground tree, background services, and VM processes. Use one CPU core as 100%. Record host pressure and swap separately. Avoid counting guest usage again in host totals. Flag missing counters, shared pages, and short peaks that sampling may miss.
- The new numeric limits are proposed acceptance thresholds. Fix them before collecting comparison results. Investigate a miss and repeat the reference before promotion. Classify noisy or incomplete evidence as inconclusive. Keep the existing NB-14, NB-21, and NB-33 requirements for their respective decisions.
- Save a private report per profile with the revision, environment, capability matrix, measured deltas, known failures, rollback result, and decision. Publish only reproducible synthetic cases. The desktop client may consume the same CLI state and controls once the roadmap prerequisites pass.
