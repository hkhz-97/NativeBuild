# Upstream research and compatibility cases

These are source reviews and compatibility checks for the [roadmap](roadmap.md). The SQLite fixture uses esbuild. The PostgreSQL fixture uses Vitest, TypeScript and node-postgres. Both fixtures pin development dependencies in npm lockfiles. NativeBuild invokes the installed npm CLI.

| Project | Use in NativeBuild | License at reviewed revision |
| --- | --- | --- |
| Nextest | Adapt the Unix process ownership model for NB-02 | [MIT or Apache-2.0](https://github.com/nextest-rs/nextest/blob/c8d5aac098b5c0cd2bb74820409466922891a762/Cargo.toml#L17) |
| Vitest | Invoke the project CLI and check its report in NB-05 and NB-09 | [MIT](https://github.com/vitest-dev/vitest/blob/v4.1.12/LICENSE) |
| notify | Trial the Rust debouncer in NB-11 | [MIT or Apache-2.0](https://github.com/notify-rs/notify/blob/7edda71990a9c7f05c3e5e64cf873e1f0652d858/notify-debouncer-full/Cargo.toml#L1-L26) |
| esbuild | Bundle the Phase B fixture with the installed JavaScript API | [MIT](https://github.com/evanw/esbuild/blob/v0.28.2/LICENSE.md) |
| Moby patternmatcher | Use matching behavior as reference cases in NB-12 | [Apache-2.0](https://github.com/moby/patternmatcher/blob/5a6d8429a19bb6948a372ff19e86fe83599a04b7/LICENSE) |
| BuildKit | Use the Dockerfile frontend and worker in NB-12 to NB-14 | [Apache-2.0](https://github.com/moby/buildkit/blob/f207f8b51ea77c144e61643a9cb167a8f723e48e/LICENSE) |
| Apple Container | Invoke the macOS CLI in NB-13 | [Apache-2.0](https://github.com/apple/container/blob/762220b3d13518565d5388996175ecc41b05d2f7/LICENSE) |
| umoci | Inspect and unpack fixtures independently on Linux in NB-13 | [Apache-2.0](https://github.com/opencontainers/umoci/blob/f5d1219acaf67127ebacf6306776d3ff465735ea/COPYING) |

These licenses apply to the linked projects. Before vendoring code or redistributing tools, record the exact revision and review license, attribution and notice requirements for the files shipped.

## Local build reuse and test workers

[Turborepo's caching guide](https://github.com/vercel/turborepo/blob/main/apps/docs/content/docs/crafting-your-repository/caching.mdx) describes fingerprinting inputs for deterministic tasks. NativeBuild applies that idea locally. It checks both the installed modules and the previous standalone directory before reporting a hit. It keeps test results out of the build cache.

[Vitest's performance diagnostics](https://github.com/vitest-dev/vitest/blob/a718e12109d7b98bac10c9f376dfeb6fe1ec309f/packages/vitest/src/node/cli/doctor.ts#L65-L155) inspired the worker trials. Compare the [worker pools](https://vitest.dev/config/pool.html) with the same worker limit, isolation and assertion checks. A VM pool failed a suite in one trial and stalled in another. The CLI offers isolated threads as an explicit option and retains the project defaults for verification.

The [Vitest filesystem cache](https://github.com/vitest-dev/vitest/blob/a718e12109d7b98bac10c9f376dfeb6fe1ec309f/packages/vitest/src/node/cache/fsModuleCache.ts#L370-L420) and [Node compile cache](https://github.com/nodejs/node/blob/bc2e01dcf6acd5cf7d169b5f26cf89abaaeb41f1/src/compile_cache.cc#L252-L280) helped identify path-sensitive entries. Each NativeBuild run gets its own snapshot path. The threads option shares a private Node cache within one invocation and discards it afterwards. These changes use the installed tools and original implementation code.

## Nextest

The [Unix runner](https://github.com/nextest-rs/nextest/blob/c8d5aac098b5c0cd2bb74820409466922891a762/nextest-runner/src/runner/unix.rs#L26-L193) creates a dedicated process group. The [task runner](../src/task.rs) uses a process group per check and allows 300 ms for graceful shutdown before escalation. Check that the group still belongs to the task before signalling it. Detached children may escape the group.

**Regression case.** Launch a fixture that creates a child holding a loopback port. Start a second project on another port. Cancel only the first task. Verify that its port becomes available, the second listener responds and the cancelled run cannot emit a current success. Record acknowledgement and actual shutdown separately.

## Vitest

The fixture now uses Vitest 4.1.12. We checked the [CLI options](https://vitest.dev/guide/cli.html), [selection code](https://github.com/vitest-dev/vitest/blob/v4.1.12/packages/vitest/src/node/specifications.ts) and [reporter](https://github.com/vitest-dev/vitest/blob/v4.1.12/packages/vitest/src/node/reporters/json.ts). The [live regression](../tests/phase_c.py) verifies the earlier cases below with this pin. Changing `pricing/price.mjs` produces one direct test and three statically related tests. Running the broader suite also exercises the computed lookup.

The [related-test implementation](https://github.com/vitest-dev/vitest/blob/v4.0.18/packages/vitest/src/node/specifications.ts#L141-L198) follows dependencies exposed by Vite. A computed import can escape that graph. A nonempty selection alone cannot establish complete coverage. Use the project's own `vitest related --run` from its root and retain its full check.

The [upstream selection test](https://github.com/vitest-dev/vitest/blob/v4.0.18/test/cli/test/git-changed.test.ts#L37-L50) inspired the synthetic pricing module.

| Fixture | Expected behavior when the module changes |
| --- | --- |
| Direct import, indirect import, re-export | Run all three dependent tests. Show the closest test first. |
| Independent module | Keep it outside the narrow selection. |
| Lookup through `import(pathFromConfig)` | Widen to the affected domain even if the other three tests were selected. Run the full suite if the domain is unknown. |
| Deleted module or shared test setup | Run the broad check. |

The [JSON reporter](https://github.com/vitest-dev/vitest/blob/v4.0.18/packages/vitest/src/node/reporters/json.ts#L102-L122) can report success when the configuration permits zero tests. Feed the gate this synthetic report with exit code zero. It must reject the run. Repeat with a stale report and a new process failure.

```json
{"success":true,"numTotalTests":0,"numPassedTests":0,"numFailedTests":0}
```

## notify

The Phase B trial compared two notify 8.2 backends on macOS. With FSEvents linked, median startup plus packaging for a 1 KiB file rose from 2.50 ms to 3.34 ms across 60 interleaved runs per binary. Recursive kqueue registration opened entries even inside generated directories. The [single-project watcher](../src/watch.rs) instead polls metadata using the same exclusions as the source snapshot and periodically checks file contents. Revisit native events when measuring larger projects in NB-11.

Trial `notify-debouncer-full` against the [macOS removal regression](https://github.com/notify-rs/notify/blob/7edda71990a9c7f05c3e5e64cf873e1f0652d858/notify-debouncer-full/src/lib.rs#L3337-L3414). Create a watched source file, wait for the initial event, then edit and delete it rapidly. The final state is absent. Invalidate the affected selection even when the OS delivers a burst of events. On a [rescan request](https://github.com/notify-rs/notify/blob/7edda71990a9c7f05c3e5e64cf873e1f0652d858/notify-debouncer-full/src/lib.rs#L703-L706), rebuild NativeBuild’s source snapshot as well as refreshing watcher state.

The [two-project check](../tests/measure_watch.py) exercises rapid deletion on the polling implementation. The watcher compares the final state with the last passing snapshot and selects all tests for a deletion.

## PostgreSQL

The [PostgreSQL 18 initialization options](https://www.postgresql.org/docs/18/app-initdb.html) and [socket settings](https://www.postgresql.org/docs/18/runtime-config-connection.html) inform the disposable cluster setup. NativeBuild uses `--no-sync` only for newly created, throwaway test clusters. The fixture uses the [node-postgres connection API](https://node-postgres.com/features/connecting) with an explicit Unix socket path. We exercised the native binaries distributed by [embedded-postgres](https://github.com/leinelissen/embedded-postgres) in a temporary directory. The CLI also accepts a trusted PostgreSQL 18 installation on `PATH`.

## Moby patternmatcher and BuildKit

Use [ignore parsing](https://github.com/moby/patternmatcher/blob/5a6d8429a19bb6948a372ff19e86fe83599a04b7/ignorefile/ignorefile_test.go) and [negation cases](https://github.com/moby/patternmatcher/blob/5a6d8429a19bb6948a372ff19e86fe83599a04b7/patternmatcher_test.go#L36-L61) to check the planner. Compare it with the [BuildKit ignore tests](https://github.com/moby/buildkit/blob/f207f8b51ea77c144e61643a9cb167a8f723e48e/frontend/dockerfile/dockerfile_dockerignore_test.go#L95-L181). Keep the native path conservative until it agrees.

| Input | Expected result |
| --- | --- |
| Exclude `assets/*`, then add `!assets/logo.svg` | Include the logo and omit a sibling file. |
| Root ignore file plus `Dockerfile.dockerignore` | The Dockerfile-specific rules take precedence. Check the actual copied files. |
| A line containing only `!` | Reject invalid rules before publishing output. |
| Parent image with an [inherited build instruction](https://github.com/moby/buildkit/blob/f207f8b51ea77c144e61643a9cb167a8f723e48e/frontend/dockerfile/dockerfile_onbuild_test.go#L363-L418) | A child without an explicit `RUN` may still execute code. Delegate the complete build or refuse it. |

The [comparison script](../tests/image_reference.py) runs these synthetic cases with the default Dockerfile frontend. The [Docker context rules](https://docs.docker.com/build/concepts/context/#dockerignore-files) define ignore precedence. The Rust matcher implements ordered globs and parent matches and rejects syntax outside its supported subset. The [BuildKit scratch defaults](https://github.com/moby/buildkit/blob/master/frontend/dockerfile/dockerfile2llb/image.go#L348-L374) informed the local writer’s working directory and Linux path. Compare the resulting files and runtime settings independently of layer compression and history.

### Try the current refusal behavior

Run after the [release build](../README.md#try-it). This local probe uses only temporary synthetic input. It exercises both names for ignore files without starting a worker.

```sh
python3 - <<'PY'
from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory

with TemporaryDirectory() as root:
    for name in (".dockerignore", "Dockerfile.dockerignore"):
        context = Path(root) / ("case-" + name)
        context.mkdir()
        (context / "Dockerfile").write_text("FROM scratch\nCOPY logo /logo\n")
        (context / "logo").write_text("sample")
        (context / name).write_text("logo\n")
        output = Path(root) / "image"
        result = run(["./target/release/nativebuild", "build", context,
                      "linux/arm64", output], capture_output=True, text=True)
        assert result.returncode == 1 and name in result.stderr
        assert not output.exists()
        print("Rejected", name)
PY
```

## Apple Container and BuildKit exports

The live ARM64 tests use [Docker Buildx](https://docs.docker.com/reference/cli/docker/buildx/build/#metadata-file) and the [OCI exporter](https://docs.docker.com/build/exporters/oci-docker/). NativeBuild reads the reported image digest and checks it against the root OCI descriptor. It requests a single platform with provenance disabled for these local exports. A release pipeline would need a separate policy for attestations. No automatic registry upload or release workflow is configured.

Buildx adds a [node identifier](https://github.com/docker/buildx/blob/v0.38.1/util/confutil/config.go#L117-L141) to its [context synchronization key](https://github.com/docker/buildx/blob/v0.38.1/build/opt.go#L595-L599). Each disposable Docker configuration gets a 16-character identifier derived from the complete approval, including the context digest. A live test with the same project and worker reused old bytes after a same-size edit with an unchanged timestamp. Scoping the identifier to the snapshot fixed that failure. Changed snapshots can transfer the entire filtered context. Unchanged builds retain their identifier without retaining client credentials. The file name is a Buildx implementation detail. Recheck context transfer sizes after upgrades. It does not partition the worker’s layer cache.

Use the [Apple CLI flags](https://github.com/apple/container/blob/762220b3d13518565d5388996175ecc41b05d2f7/docs/command-reference.md#L127-L156) to request a stage, platform and OCI output. The [Linux build implementation](https://github.com/apple/container/blob/762220b3d13518565d5388996175ecc41b05d2f7/Sources/ContainerCommands/Build/BuildOptions+LinuxBuild.swift#L326-L358) loads the OCI archive into its image store. Test the installed version for destination handling, imported tags and cleanup. An Apple build may start a Linux VM. Require explicit permission for that route.

For a configured BuildKit worker, use the [Dockerfile frontend](https://github.com/moby/buildkit/blob/f207f8b51ea77c144e61643a9cb167a8f723e48e/cmd/buildctl/build.go) with local context and Dockerfile inputs. Request [OCI export](https://github.com/moby/buildkit/blob/f207f8b51ea77c144e61643a9cb167a8f723e48e/README.md#L425-L437) and a [metadata file](https://github.com/moby/buildkit/blob/f207f8b51ea77c144e61643a9cb167a8f723e48e/README.md#L727-L737). Keep the worker address, target and platform explicit.

**Compatibility case.** The current writer produces a directory. A worker can produce an archive. Inspect members before extraction into a private temporary directory. Reject path escapes, invalid entries, unexpected platforms or mismatched digests. Verify the layout and then publish it atomically. Confirm that cancellation leaves no final output. Compare the effective filesystem, image configuration and platform even when tar order changes the digest.

## umoci

Use [machine-readable image statistics](https://github.com/opencontainers/umoci/blob/f5d1219acaf67127ebacf6306776d3ff465735ea/cmd/umoci/stat.go#L40-L65) and [bundle unpacking](https://github.com/opencontainers/umoci/blob/f5d1219acaf67127ebacf6306776d3ff465735ea/cmd/umoci/unpack.go#L37-L63) on a disposable Linux worker. For a trusted copy of the example layout in `image/`, run these proposed probes with a fresh bundle path.

```sh
umoci stat --json --image image:latest
umoci unpack --image image:latest bundle
cmp example/index.html bundle/rootfs/index.html
```

Check ownership, permissions and image configuration separately. These probes test interoperability. They do not prove complete specification compliance or start the data image. Boot a separate executable fixture to test runtime behavior. The [older OCI image tools](https://github.com/opencontainers/image-tools#project-status) direct users toward umoci for image manipulation.

## Node SQLite

The [Node 26.12.1 database location tests](https://github.com/nodejs/node/blob/v26.12.1/test/parallel/test-sqlite-database.js#L533-L577) cover file-backed, closed and in-memory connections. The [SQLite adapter](../src/node/sqlite.mjs) compares the path returned by the open connection with its own file and verifies that the file identity has stayed the same. A matching environment variable alone cannot establish that the database is the expected one.

## npm and esbuild

The [npm ci contract](https://docs.npmjs.com/cli/v11/commands/npm-ci/) and [CLI implementation](https://github.com/npm/cli/blob/latest/lib/commands/ci.js) informed the install boundary. NativeBuild runs the installed CLI in a new directory containing only the reviewed manifest and lockfile. The [offline integration test](../tests/install.rs) checks that the postinstall hook stays disabled and that a second run reuses the saved installation.

The [esbuild JavaScript API](https://esbuild.github.io/api/#bundle) allows the fixture to bundle and minify the entry point in memory. The [platform package resolver](https://github.com/evanw/esbuild/blob/main/lib/npm/node-platform.ts) informed the decision to retain optional platform packages even with install scripts disabled. The [production fixture](../fixtures/sqlite-web/build.mjs) hashes the resulting bytes and verifies the served bundle URL and contents.
