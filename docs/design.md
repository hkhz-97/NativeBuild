# NativeBuild design

NativeBuild aims to shorten the wait between an edit and the first useful test result on Apple Silicon. A separate Linux build checks whether the application runs on its target platform. Timing each step helps distinguish a slow type check from a busy build worker or a large upload.

The [current prototype](../README.md) packages trusted static files into an OCI image layout. It supports a limited `FROM scratch` format. The CLI runs local checks, builds web assets, watches two projects and manages disposable SQLite and PostgreSQL databases. It can also delegate an image build to one approved worker. The desktop client is a proposal. The [roadmap](roadmap.md) defines the delivery order and acceptance checks.

## What happens after an edit

The [watcher](../src/watch.rs) polls metadata for the same paths the snapshot includes. It starts with a 150 ms interval, backs off for expensive scans and groups nearby edits. After a change or three seconds of waiting, it checks the full source hash. While a check is active, it polls for edits and verifies the source hash again before accepting the result. A superseded check ends as cancelled. The next Vitest selection compares the new snapshot with the last passing one so an unrelated save cannot hide a known failure.

Each watcher requires an approval for its own project and command. A changed package manifest, included JSON or JSONC file, supported lockfile, Node pin or detected tool identity invalidates the session on the next changed snapshot. This includes data files because TypeScript configuration can extend arbitrary JSON files. Opting into `watch fast` authorizes subsequent test code changes during this session. Automatic installation, database tasks and production builds are excluded. Ctrl+C ends the session.

**Check all** runs the project's complete verification command against a fixed source snapshot. The timeline shows local tests, database integration, Linux verification, and CI separately. A skipped database check stays visible even when the local tests pass. Saving a file never triggers a deployment.

**Open preview** starts a development server on its own loopback port. The app shows the URL, logs, and memory use. **Stop** targets only processes owned by the selected run. Closing the window leaves explicitly started work running.

## One execution path

The Rust CLI owns scheduling, subprocesses, cancellation, and a local SQLite timeline. A SwiftUI app and menu bar item invoke the same commands and consume versioned JSON events. Reopening the window reconnects to the existing run.

Each event identifies the project, source hash, run and task. Start and finish events record timing, status, exit code and any reason for skipping work. The CLI keeps late events under their original run ID. Opening the timeline upgrades schema 1 to 2 in a transaction. The `details` column records counts, selection reasons and durations. With the optional static scheduler, the first acquisition upgrades schema 2 to 3 to store active requests and claims. Older binaries cannot reopen newer schemas. Use a separate `NATIVEBUILD_HOME` for each release when comparing them.

Inspection reads project metadata without executing project code. The CLI uses a minimal environment, forwards task output to stderr and stores run metadata in the timeline. Benchmark reports contain aggregate timings. Future worker profiles will need explicit authorization and credential storage.

Scheduled verification keeps the [serial workflow](intelligent-task-scheduler.md#6-workflow-behavior) inside one reservation. The [stage model](../src/core/workflow.rs) resolves the child resource requirements before admission. The runner checks the prepared job against that plan after waiting. This keeps single-slot verification possible even when later stages need exclusive resources.

## Next.js type checks

The [Next.js profile](../src/node/next.rs) recognizes two complete scripts and invokes the tools directly. It validates Next.js and TypeScript against the root dependency specifications and resolved package versions in an npm lockfile. It rejects symlinked entry points. Inspection reports the optional compiler separately, so a project check can still run when the native compiler is absent.

The [snapshot](../src/workspace.rs) includes JavaScript, TypeScript, declaration files, JSON, common configuration and stylesheet formats, and supported assets such as MDX. Up to six workers hash and copy files. They combine the hashes in path traversal order. The existing byte and entry limits still apply. The snapshot omits media, other unsupported extensions, tool worktrees, root output directories, environment files and common secret filenames. A nested `credentials.ts` module and source directories such as `src/app/private` are eligible for local Next.js checks. Ordinary snapshots and image contexts retain their original exclusions.

A task approval covers the selected inputs, command and entry point identities. The project’s installed dependency tree is shared through a symlink. Manifest checks cover the two direct tools. Transitive packages, dynamic configuration reads and modifications inside the shared installation remain the operator’s responsibility. Use the original release check for projects with custom output paths, workspace links or configuration inputs outside this profile.

Each run starts without `.next` or `next-env.d.ts`. After type generation, the runner requires nonempty regular files at `.next/types/routes.d.ts` and `next-env.d.ts` before starting TypeScript. Both compiler choices use [incremental compilation](https://www.typescriptlang.org/tsconfig/incremental.html) with a private build-info file. The cache key includes project, task flavor, tool identities, platform, configuration and lockfile. A failed step leaves the last successful cache intact. A successful fast check leaves the full and CI checks pending.

## Application builds and tests

The [application planner](../src/node/app.rs) recognizes exact scripts on top of the Next.js profile. Each approved job fixes the source hash, tool entry points and stage order. Each of these tasks needs a heavy slot. Project type checks in `verify` use the project’s compiler and a private incremental cache. Only successful type checks update that cache. The separate fast compiler stays optional.

Inspection reads shared source files once and computes the Next.js and application hashes separately. Each profile keeps its own file selection, ordering and approval. If an application-only input exceeds the snapshot limit, the CLI retries the smaller type check profile. Execution still copies approved inputs and checks the resulting hash.

TypeScript interprets relative paths from the location of its build information. During `verify` the project compiler writes `.next/cache/.tsbuildinfo` at the location used by Next.js. The first check can restore only a successful verification type check under the new cache key. The CLI saves the result before tests, then restores it again for the build in case tests changed or removed it. Next.js decides which files need rechecking. Both compiler invocations still run on projects that enable Next.js type checking. Standalone type checks retain their original root-level file.

Application inputs extend the type check snapshot with repository documentation such as Markdown and SVG, shell scripts, snapshot files, Dockerfiles and assets under supported application directories. Large unrelated media outside these directories can be omitted. Review [the file rules](../src/workspace.rs) for custom inputs. The CLI copies installed npm modules into the workspace and checks the destination of relative npm binary links. It rechecks approved tool identities after any queue wait and the copy. It does not validate the contents of every transitive dependency. Project code still runs with the operator's permissions.

On macOS, the CLI can validate independent packages in parallel after cloning the dependency tree. Cleanup partitions large installations among up to eight private temporary directories. The CLI removes those directories concurrently with the rest of the snapshot and waits for every worker before returning. Ordinary temporary directory cleanup handles small trees and any remaining entries. Process timings include cleanup, which occurs after the timeline records the task outcome.

For `build` and `build-reuse`, the CLI tries to create an empty private directory at the same path for each run of a project. This lets Turbopack recognize paths in its compiler cache. The name uses a short project hash under the system temporary directory. If anything already occupies the path, including a symlink, the CLI leaves it alone and creates a randomly named directory. Each build still takes a fresh snapshot and verifies its hash. Tests and verification use random paths.

The [build exporter](../src/node/app_build.rs) checks the build ID, server entry point and static tree. It assembles the standalone directory with current static and public assets in private staging before publishing under `builds/RUN_ID`. A separate [Next.js build cache](https://nextjs.org/docs/app/guides/ci-build-caching) can restore `.next/cache` across build and verification runs. The exporter uses independent copies, with copy-on-write clones where available on macOS. A process holding an open file in the work directory cannot change the exported copy through that handle. Failed publication rolls back the compiler cache.

Ordinary `build` and `verify` always invoke Next.js. The separately approved `build-reuse` task can return an earlier successful compilation from that task for the same project, source snapshot, platform, tools and command. It [hashes](../src/node/tree_hash.rs) the installed module tree and published output, including file contents, paths, permissions and relative links. The first run fingerprints the private dependency copy before compilation and the staged output before publication. A hit returns the original artifact, records `details.reused_from_run_id` and marks only the build as cached. Changes to network responses, the clock and other inputs outside the snapshot can go undetected. Use a fresh build when those matter.

The [Vitest adapter](../src/node/app_vitest.rs) requests a fresh report and reconciles each assertion with its totals. It records a digest of sorted file paths, test names and statuses for comparisons. Related selection relies on Vitest's dependency graph. Runtime imports and computed file reads can escape that graph. Affected runs leave full verification pending even after a broad fallback.

The separately approved `test-threads`, `integration-threads` and `verify-threads` tasks pass `--pool=threads --isolate` to Vitest. The CLI creates a fresh `NODE_COMPILE_CACHE` inside the snapshot immediately before Vitest runs. Workers share compiled code for that invocation. Database tests receive the same private cache setting after the server adapter clears unrelated variables. Standard commands and affected tests retain the project pool.

The CLI records a second diagnostic digest when test titles contain UUIDv4 tokens. It preserves paths, outcomes, duplicates and the text surrounding each token. This can explain unstable titles. The comparison still requires the exact digest to match.

Next.js builds complete only after validation and publication. The exporter checks the source tree just before copying it and validates private clones. If publication fails, the build check fails and the event leaves `details.completed.build` unset.

The [database adapter](../src/node/app_db.rs) checks the server identity and verifies every expected SQL filename in the migration ledger using a new connection. Tests exercise the schema itself. An optional development origin is part of the approval. Database tests receive that value as `APP_URL` and a fresh random `INTEGRATIONS_ENC_KEY`. A missing PostgreSQL toolchain, incomplete ledger or skipped database coverage prevents a full pass. The local full indicator requires successful verification including the database stage. Linux and CI stay independent. The application profile does not start arbitrary Compose services or run custom deployment scripts.

## Two synthetic workloads

### SQLite web app

Opt in with `"nativebuild": {"sqlite": "web.mjs"}` in `package.json`, an exact Node version in `.node-version` and a regular `web.mjs` file. The [embedded adapter](../src/node/sqlite.mjs) runs on the approved snapshot. It binds its own IPv4 loopback listener before loading application code. It creates a new SQLite file under the snapshot's private `.nativebuild` directory and sets `DATA_DIR` to that directory. The profile uses the supplied database connection throughout.

Implement these exports as shown in the [fixture](../fixtures/sqlite-web/web.mjs).

| Export | Contract |
| --- | --- |
| `createApp(db)` | Return an HTTP request handler. Keep setup read-only. The adapter owns the listener, database and shutdown. Preview accepts GET only. |
| `async journey({ request, db })` | Await ordered mutations and assert the resulting rows. Call `request(path, { method, role, body })` with a local path, a role and an optional JSON body. Check the returned `status` and `text`. Return a non-sensitive summary for stderr. |
| `routes(db)` | Return a nonempty array of GET expectations with `path`, `role`, `status` and a nonempty `contains` string. The handler receives the role in `x-role`. These are synthetic test identities. |

The adapter verifies a fresh server identity before the journey. It rechecks the database path and file identity before mutations. The preview and verification use separate snapshots. A completed journey marks the database check. A successful verification marks the full profile and database checks. Neither result proves Linux or CI compatibility. Preview status is separate from tests.

HTTP checks compare status, redirects, content, and permissions for every generated route and role. An empty route list fails verification. Only proven read-only requests can run concurrently. Mutations retain their order, and the final database state must match the reference run. Cancellation removes only the run's own resources.

### Production web build

The [fixture manifest](../fixtures/sqlite-web/package.json) opts only `build` into installation. The [installer](../src/dependencies.rs) stages the approved manifest and lockfile in a private directory. It uses a fresh npm home and suppresses install hooks. A lock serializes cold installs for the same project, platform, toolchain, flags and input bytes. A successful install supplies a private copy of `node_modules` to each task. Failure or cancellation leaves the task unable to start.

The build runs in a fresh snapshot with `NODE_ENV=production`. The [fixture](../fixtures/sqlite-web/build.mjs) checks its minified bundle, HTML and image over loopback. After a successful exit the [exporter](../src/production.rs) stages a nonempty tree of regular files from `dist/` beside the destination, then renames it into `builds/RUN_ID/`. The timeline records the build outcome separately from preview, database, Linux and CI checks. The CLI retains completed builds and install caches locally.

### PostgreSQL test suite

The [fixture manifest](../fixtures/postgres-suite/package.json) pins Vitest and supplies a positive `nativebuild.vitest.minimumTests`. The `install` array lists the enabled tasks. Only an explicitly approved full or integration run can populate their installation cache. A cold fast run fails with setup instructions. Each run receives a private copy. On macOS the CLI attempts a copy-on-write directory clone, validates the entries and falls back to copying regular files on unsupported filesystems.

The [selector](../src/node/vitest.rs) pairs changed files with matching `.test` and `.spec` names. The [runner](../src/node/fast.rs) prints direct results before asking the pinned Vitest for related tests. Shared infrastructure, deletions, configuration, migrations and empty selections trigger a broad run. A textual check for computed imports can widen the selection even when Vitest found tests. The optional `isolatedDomains` list lets the project declare that computed imports inside a directory only target that domain. Remove a declaration if the boundary is uncertain. Selection is a heuristic. Full verification remains necessary.

The [full script](../fixtures/postgres-suite/full.mjs) regenerates route types in the snapshot on every invocation, runs TypeScript, checks the fixture's lint rules and dependency versions, then runs the full suite. The [report gate](../src/node/gate.rs) requires successful process completion, a new regular report, a start time inside the run and consistent passing assertions meeting the current threshold. A cancelled run cannot pass. Full verification leaves database status pending.

The [database supervisor](../src/services/postgres.rs) checks the selected binaries, initializes a private PostgreSQL 18 cluster and waits for the owned server's PID, data directory, socket and readiness state. It disables TCP. It rejects inherited PostgreSQL settings before starting the server. The [integration task](../src/node/integration.rs) passes the generated connection only to `node integration.mjs`. The fixture checks the server's data directory, user, database, socket connection and empty public schema before running SQL. It tests a valid purchase and a rejected negative quantity. The supervisor stops the cluster before removing its directory. A missing tool pair marks the integration run incomplete.

## Resource and cache boundaries

By default the [scheduler](../src/core/scheduler.rs) uses an exclusive file lock in the state directory. A production build, full check, SQLite journey or verification, PostgreSQL integration or broad Vitest run holds the single heavy slot. Waiting jobs remain cancellable. Syntax checks, type checks, direct and related tests can run concurrently with that work. A separate preview keeps serving its original snapshot.

The [opt-in static queue](intelligent-task-scheduler.md#static-scheduling) coordinates CLI processes that share a state directory. One transaction reserves the required slots and exclusive resources before snapshot preparation. A shared lock keeps scheduled heavy work mutually exclusive with legacy commands. The [ordering policy](intelligent-task-scheduler.md#ordering-and-fairness) chooses among waiting requests. A grant rotates the project in that same transaction. The queue retains claims through publication and cleanup. Narrow tests that need a broad suite normally reapply for heavy capacity under the same request ID. With `--no-wait` the original reservation already includes broad capacity.

[Queue controls](../src/core/queue/controls.rs) use the same SQLite write transaction boundary as admission. A machine pause survives CLI restarts. A live priority change preserves the enqueue timestamp and project turn. After commit, the client wakes waiters. The [observer](../src/core/queue/cli.rs) checks for database changes between periodic owner probes. The [diagnostics](../src/core/queue/diagnostics.rs) read claims and probe leases without granting slots or migrating the timeline.

The [adaptive strategy](intelligent-task-scheduler.md#cpu-and-memory) adds CPU and RAM estimates to the same claims. The clients share one host reading and recovery state in SQLite. They take new readings only during adaptive admission. The optional process-tree diagnostics remain independent.

An owner can be waiting before it has a run ID. Use `queue cancel` for a waiting request and `stop` for a running task. [Ownership locks](../src/core/lease.rs) and process group checks keep a surviving worker from losing its reservation after a CLI crash. A waiter or the next client can reconcile abandoned requests without a separate scheduler process.

Each worktree has separate dependencies, generated files and incremental compiler state. The local keys include project identity, relevant input files, tool identity, operating system and architecture. Future Linux worker keys also need to account for the C library, Node ABI and relevant nonsecret settings. Mutating tests and network checks always run again.

## How an image build chooses a worker

The separate [offline inventory](containerization.md#nb-34--explain-every-dependency) can identify potential routes and blockers before a worker is available. Its review digest covers scanned inputs and optional worker metadata. It grants no build authority.

Before a build starts, the plan shows the target platform, reachable stages, context size, selected worker, and reason for each decision. The [CLI](../README.md#build-a-linux-image) supports two modes.

| Mode | Behavior |
| --- | --- |
| `native-only` | Package only the verified static subset on macOS. Reject unsupported instructions with a reason and source location where available. |
| `auto` | Use the same subset locally. Delegate a more complex Dockerfile in full to a compatible worker approved for that project. Stop if none is available. |

The [stage analysis](../src/image/stages.rs) follows named bases, numeric and named `COPY --from` references, build mounts and locally inherited `ONBUILD` instructions. It reports uncertainty for external images and dynamic references. This is a conservative preview of a subset of the [BuildKit frontend](https://github.com/moby/buildkit/tree/master/frontend/dockerfile/dockerfile2llb). Stage hints never trim the build inputs. The [context scanner](../src/image/context.rs) applies hard exclusions and project ignore rules, hashes the selected files and repeats the checks when staging a private copy.

The [planner](../src/image/plan.rs) binds approval to the plan, source and endpoint. It reads local metadata without connecting. The worker adapter checks the executable and socket again after waiting for the heavy job slot. File identity includes change time to catch in-place edits with preserved size and modification time. Docker checks the engine platform before sending context. Separate trusted Unix sockets can select Docker Buildx or buildctl. Each trust domain needs its own worker, including its cache.

Apple Container requires an explicit ARM64 route and may start a VM. Its per-user service uses the approved canonical home directory, device and inode. The adapter rejects a different home after approval. Reinspect delegated image plans created before this change. These checks assume trusted local tools, worker and workspace. They do not authenticate a remote server or protect against an attacker controlling the host.

One worker handles the entire build to preserve cache mounts, file ownership, and stage ordering. Splitting at each `RUN` would require moving filesystem snapshots between workers. A custom VM or system call layer would add maintenance before we know whether Linux execution accounts for the delay.

## Evidence for expanding native packaging

The local writer streams one layer to a temporary file. The [verifier](../src/image/verify.rs) checks the selected manifest, config and layers before an exclusive rename publishes the directory. Layer files stay inside the tar stream. The local writer still assumes an immutable trusted checkout. A Linux path index must preserve symlinks, ownership, permissions, and layer deletions independently of the host filesystem.

The [scratch comparison](../tests/image_reference.py) checks file contents, owner, mode and runtime configuration against BuildKit. Tar ordering and timestamps can change digests without affecting runtime behavior. Check the [OCI layout](https://github.com/opencontainers/image-spec/blob/main/image-layout.md) independently, verify each stored blob digest and uncompressed [DiffID](https://github.com/opencontainers/image-spec/blob/main/config.md), then start a runnable fixture on its target platform. Exercise native modules, fonts, static assets, writable directories, and the health endpoint. An unexplained difference blocks the native route.

## Measuring an improvement

Compare the reference and candidate on the same source, toolchain, platform, database snapshot, worker count, and resource limits. Randomize run order. Separate cold starts with network access from empty caches with preloaded base images. Repeat warm builds with no edits, a small UI change, a shared module change, and a lockfile change.

Start with five runs per scenario and collect at least twenty warm samples for the distribution. Report the median, p95, and sample count. Record time to first useful result and time to completion separately. Break down queue time, context transfer, execution, export, and any publication. Track memory including the VM, swap, cache hits, and test outcomes.

Seed known failures in disposable fixtures to catch missing coverage. A faster partial run cannot establish an improvement in the full suite. The proposed threshold for maintaining additional native build logic is a 20% reduction in median end-to-end time on equivalent workloads with no unexplained differences.
