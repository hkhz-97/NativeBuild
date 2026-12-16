# Containerization and Docker retirement

**Phases D4–D8 · Work before the desktop UI**

The goal is to take a supported project from checkout to a running stack, a complete test suite, and a verified OCI image on a clean Apple Silicon Mac with Docker absent. The same project must be able to publish that image to an approved registry and verify it in Linux CI. Keep native execution available for fast local feedback. Use Linux containers when a service, production image, or required check needs Linux.

The [offline inventory](../README.md#inspect-container-dependencies-offline) reports likely dependencies and blockers. The [current image pipeline](../README.md#build-a-linux-image) plans builds and verifies OCI output. The live [fixture results](measurement-template.md#linux-images) cover Docker on ARM64. Apple Container and standalone BuildKit have adapter tests. Their live behavior, the runtime commands below, Compose compatibility, and the migration remain unverified. New runtime, service, network, volume, Compose and registry commands in this plan are proposals.

## Delivery order

Use NB-34 through NB-45 as the suggested landing order. The prerequisite column defines the dependency graph. After NB-34, Compose planning can proceed alongside image work. After NB-35, registry work can proceed alongside the runtime. After NB-37, scheduling, networks, and storage can proceed independently. Keep the current D2 and D3 priorities in the [roadmap](roadmap.md).

| Phase | Change | Requires | Main files or proposed modules |
| --- | --- | --- | --- |
| D4 | NB-34 · Inventory and execution plan | NB-12 | `src/detect.rs`, `src/image/plan.rs`, `tests/image_reference.py` |
| D4 | NB-35 · Docker-independent builds | NB-34, NB-13 worker adapters | `src/image/{apple,buildkit,verify}.rs`, `tests/measure_images.py` |
| D5 | NB-36 · Run a verified image | NB-35, NB-14 fixture checks | `src/runtime/{mod,apple}.rs`, `tests/phase_d.py` |
| D5 | NB-37 · Manage a service | NB-36, NB-30 | `src/runtime/lifecycle.rs`, `src/timeline.rs`, `src/main.rs` |
| D5 | NB-38 · Schedule mixed work | NB-37, NB-31 | `src/core/{scheduler,queue,monitor}.rs`, `tests/measure_mixed.py` |
| D6 | NB-39 · Networks and discovery | NB-37 | `src/runtime/network.rs`, `tests/networks.py` |
| D6 | NB-40 · Volumes and databases | NB-37 | `src/runtime/volume.rs`, `src/services/`, `tests/volumes.py` |
| D7 | NB-41 · Read Compose files | NB-34 | `src/compose/plan.rs`, `fixtures/compose/`, `tests/compose_plan.py` |
| D7 | NB-42 · Start and stop stacks | NB-38, NB-39, NB-40, NB-41 | `src/compose/stack.rs`, `src/main.rs`, `tests/compose_stack.py` |
| D8 | NB-43 · Registry transfers | NB-35 | `src/image/registry.rs`, `tests/registry.py` |
| D8 | NB-44 · Linux CI and release parity | NB-42, NB-43, NB-32 | `tests/phase_d.py`, `tests/ci/`, `docs/measurement-template.md` |
| D8 | NB-45 · Migrate and retire Docker | NB-44, NB-33 | `tests/migration/`, `docs/installation.md`, `README.md` |

Use one reviewable change per row. Start from the current main branch once its prerequisites are available. Review command syntax, defaults, approvals, and destructive actions with the operator before merging any change to those interactions. Keep each box open until the corresponding evidence exists.

The early runtime checks use disposable fixtures and local images. Keep services isolated from concurrent project work until NB-38 accounts for their claims. NB-41 can parse pull policies before NB-43 lands. Until then, NB-42 must stop during planning if a stack needs a registry transfer. NB-44 tests the combined path.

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

- [ ] Exercise the Apple adapter on a real Mac and the standalone buildctl adapter against an approved worker without a Docker daemon. Probe each separately. Bind approval to the provider, endpoint, platform, build target, cache policy, and immutable inputs. Keep caches separate across trust domains.
- [x] **Unit** — [Worker checks](../tests/images.rs) and [OCI verification](../src/image/verify.rs) reject missing workers, wrong platforms, corrupt layers and unexpected manifests. Tests cover cancellation, Apple home changes and same-size edits that preserve modification time.
- [x] **Offline comparison tools** — [Replay both fixtures](measurement-template.md#apple-container-and-standalone-buildkit) with simulated workers. Check the user, entrypoint, target, selected asset hashes, permissions, architecture and required data link. Keep live qualification separate.
- [ ] **Live** — Build both existing multi-stage fixtures cold, warm, edited, with fresh base images, and without cache. Inspect the exported [OCI layout](https://github.com/opencontainers/image-spec/blob/main/image-layout.md) independently. Verify filesystem, entrypoint, user, assets, and architecture. Record differences in image digests.
- [ ] **Measure** — Run the [paired comparison](../tests/measure_images.py) against each approved live worker. Investigate median overhead above 5%, including export. Track VM startup and cache misses separately.

## D5 · Run and schedule containers

### NB-36 · Boot the exact verified image

- [ ] Add a runtime adapter with capability checks, image import, create, start, wait, signal, and remove. Propose `nativebuild container run IMAGE@DIGEST` for one-shot Linux work. Preserve the existing `nativebuild run PROJECT TASK` contract.
- [ ] **Unit** — Reject mutable identity after approval, an incompatible target, and unsupported isolation settings before launch.
- [ ] **Live** — Generalize the existing [smoke tests](../tests/phase_d.py) to boot both verified images with Docker absent. Check non-root execution, a read-only root, writable temporary storage, and denied network access. Repeat the damaged-image cases and confirm the correct failures.
- [ ] **Measure** — Compare time to the first successful health check with the direct runtime. Investigate warm p95 overhead above 10%. Record cold VM startup separately.

### NB-37 · Manage long-lived services

- [ ] Add project-scoped `ps`, `logs`, `exec`, and `container start|stop|restart|rm`. Keep `stop RUN_ID` intact. Record starting, healthy, unhealthy, stopping, stopped, and unknown states. Return child exit codes and bound log retention. Require an explicit target and approval for interactive execution.
- [ ] **Unit** — Test duplicate starts, stale instance IDs, interrupted transitions, redaction, and concurrent stop requests. Refuse to remove foreign or ambiguously owned resources.
- [ ] **Live** — Start a service, disconnect the CLI, reconnect, inspect logs, execute a probe, restart, and stop twice. Kill the controller mid-start. Reconcile the surviving instance without launching a duplicate. Preserve an unrelated service.
- [ ] **Measure** — Over 100 cycles, require zero leaked instances, identities, or ports. Investigate p95 stop acknowledgement above 2 seconds. Measure graceful shutdown separately.

### NB-38 · Share the scheduler with native jobs

- [ ] Reserve startup work and long-lived CPU, RAM, ports, volumes, and database claims separately. Release the startup slot once ready. Keep service reservations across CLI exit until shutdown is confirmed. Count a shared VM once. Let dependents reuse a parent reservation under NB-31. Reject an impossible plan before starting a partial stack.
- [ ] **Unit** — Cover single-slot nesting, concurrent checkouts, paused admission, priority changes, cancellation, stale leases, and unavailable VM measurements. Never release a live service's exclusive claims on client exit.
- [ ] **Live** — Start PostgreSQL, run a native type check and a Linux build, and queue a full suite. Cancel a dependent, restart the CLI, and confirm the database remains available to other owners. Verify that cleanup releases every claim.
- [ ] **Measure** — Repeat the [scheduler matrix](intelligent-task-scheduler.md#experiment-matrix) with services running for 60 minutes. Apply the NB-33 hard budgets and investigate an interactive p95 regression above 5% against matched static runs.

## D6 · Connect and persist services

### NB-39 · Isolate networks and resolve service names

- [ ] Create a private network per project and checkout. Resolve service names and aliases within it. Publish requested host ports on loopback by default. Give native clients a resolved host endpoint. Require explicit approval for wider exposure.
- [ ] **Unit** — Reject conflicting ports, duplicate aliases, and unsupported network modes. Test concurrent allocation and cleanup after partial startup.
- [ ] **Live** — Boot two stacks that both use `db`. Check service-to-service DNS and a native health probe. Deny cross-project connections. Restart one database and verify discovery and cleanup.
- [ ] **Measure** — Compare 100 DNS lookups and HTTP probes with the direct runtime. Investigate p95 overhead above 10%. Require zero incorrect destinations or remaining port listeners after teardown.

### NB-40 · Preserve data across restarts

- [ ] Distinguish disposable test data, named volumes, and explicitly approved bind mounts. Default source mounts to read-only. Track ownership, mount mode, and backup identity. Keep named volumes on normal shutdown. Separate data deletion from cache cleanup.
- [ ] **Unit** — Test path escapes, link replacement, read-only writes, incompatible database versions, foreign volumes, and interrupted restores.
- [ ] **Live** — Write SQLite and PostgreSQL records, restart the stack, and compare rows, schema, and migration history. Restore a backup into fresh volumes and run the same assertions. A failed migration must leave the original data recoverable.
- [ ] **Measure** — Compare import and restore time on a fixed dataset with direct database tools. Investigate median overhead above 10%. Record disk growth and require zero lost records or leaked test volumes.

## D7 · Run existing Compose projects

### NB-41 · Preview the effective stack

- [ ] Implement a read-only `nativebuild compose plan` against the [Compose Specification](https://github.com/compose-spec/compose-spec/blob/main/spec.md). Resolve selected files, overrides, profiles, and variable precedence into a deterministic service graph. Show required approvals and missing capabilities before side effects.
- [ ] **Unit** — Test cycles, missing variables, conflicting overrides, unsafe paths, secrets in diagnostics, and unknown fields. Identify the source file, service, and field for each blocker.
- [ ] **Live** — Compare the normalized graph with `docker compose config` on a separate reference host using synthetic values. Replay the saved expectations on the clean Mac with Docker absent. Require identical effective settings for each supported field.
- [ ] **Measure** — Time an offline 100-service fixture. Investigate warm p95 above 500 ms. Require zero network requests, runtime starts, or environment file writes.

Publish a versioned compatibility table with one passing case and one rejection case per feature. The initial target is the subset below. Treat every unimplemented behavior as a blocker for projects that require it.

| Area | Target for the first supported profiles | Block until separately qualified |
| --- | --- | --- |
| Images | `image`, local `build.context`, Dockerfile, stage, platform, pull policy | Remote contexts, build secrets, SSH forwarding |
| Processes | Command, entrypoint, working directory, user, environment, `env_file`, profiles | Privileged mode, host devices, Docker socket mounts |
| Readiness | `healthcheck`, `depends_on` conditions, one-shot migrations, bounded restart policies | Unsupported restart or orchestration semantics |
| Connectivity | Project networks, aliases, explicit port mappings | Host networking, external networks, custom drivers |
| Storage | Named volumes, approved bind mounts, temporary storage | Foreign volumes, unsupported secret or config drivers |

### NB-42 · Reconcile a stack

- [ ] Add `nativebuild up` and `nativebuild down` for the reviewed plan. Support explicit project, file, profile, and service selection. Start independent services in parallel within limits. Wait for the declared readiness or successful completion condition. Stop in reverse dependency order. Repeated `up` should preserve unchanged healthy services.
- [ ] **Unit** — Verify cancellation during startup, a failed migration, unhealthy dependencies, profile changes, restart limits, and interruption during teardown. Roll back only resources created by that attempt. Keep pre-existing services and persistent data.
- [ ] **Live** — Run an API, PostgreSQL, a one-shot migration, and a web service. Inspect `ps`, follow `logs`, use `exec`, and run the complete suite. Repeat `up`, change one service, then repeat `down`. Compare readiness, failures, exit codes, and remaining resources against the reference stack.
- [ ] **Measure** — Compare cold startup, warm startup, an unchanged restart, one edited service, and teardown with Docker Compose on equivalent hardware. Investigate a median slowdown above 5%. An unchanged `up` must recreate zero services.

## D8 · Publish, verify, and migrate

### NB-43 · Transfer images by digest

- [ ] Add `nativebuild pull` and `nativebuild push` using the [OCI Distribution Specification](https://github.com/opencontainers/distribution-spec/blob/main/spec.md). Resolve tags to digests, verify each transfer, and recheck the remote manifest. Require explicit permission for each publication destination and tag. Use scoped credentials from the platform credential store or CI secret provider.
- [ ] **Unit** — Test expired credentials, forbidden destinations, moved tags, interrupted uploads, changed digests, and secret redaction. Keep registry authentication separate from build context and shared caches.
- [ ] **Live** — Push to a disposable registry, pull into an empty store, and boot the exact digest. Retry an interrupted upload and reject a mismatched layer. A build, file save, or failed approval must publish nothing.
- [ ] **Measure** — Compare transfer time and bytes with a direct OCI client against the same registry. Investigate median overhead above 10%. Require zero repeated blob uploads when the registry confirms that the layers exist.

### NB-44 · Verify Linux CI and release parity

- [ ] Add a headless workflow for native Linux workers and pin toolchain, base image, and target platform. Use a Docker-independent runtime on each required CI architecture. Retain the current pipeline while comparing results. Keep artifact signing, provenance, scans, software bills of materials, and release approvals.
- [ ] **Unit** — Reject missing checks, unsigned required artifacts, mismatched targets, and test reports from a different source or image. Keep platform results separate.
- [ ] **Live** — Run the complete reference workflows on Linux ARM64 and native AMD64 where required. Compare tests, skips, migrations, restarts, routes, assets, and health responses. Inject a known failure. Check that the verified digest is the one promoted in a disposable deployment rehearsal. An emulated run cannot qualify a native target.
- [ ] **Measure** — Compare paired CI times from checkout to verified artifact, including transfer and cleanup. Investigate median regressions above 5%. Require identical coverage and failure detection. Record any unavailable worker as pending.

Changing a production pipeline is a separate decision. Follow the [rollout rules](roadmap.md#rollout-decisions), including two consecutive successful staging releases per workload and a rollback rehearsal. The local Docker retirement test requires no production deployment.

### NB-45 · Prove Docker can be removed

- [ ] Produce a per-project migration report with every required build, service, script, test, platform, image, port, volume, and credential source. Map each dependency to a verified replacement. List unsupported behavior, the prior command, the restore point, and the owner of the migration decision.
- [ ] Once all required profiles qualify, remove Docker provider selection, socket discovery, and Docker-specific setup from the default distribution and CI jobs. Keep the previous release available for rollback. Move Docker comparisons to an isolated reference harness so routine tests can run on a clean installation.
- [ ] **Unit** — Seed references to `docker`, `docker-compose`, Buildx, credential helpers, a remote Docker host, and a mounted engine socket. Each unresolved dependency must fail qualification. Test restore after an interrupted switch.
- [ ] **Live** — Complete the clean-machine rehearsal below for both fixtures and each target profile. Verify an upgrade and a rollback. Require zero Docker invocations, socket connections, hidden remote Docker workers, skipped checks, data loss, and orphaned services.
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
