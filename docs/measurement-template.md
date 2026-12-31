# Baseline measurements

See the [benchmark history](benchmarks.md) for recent results and earlier comparisons by workload. This guide describes how to reproduce them.

Use one private copy of this sheet per project and platform. Keep run IDs, paths and logs out of the public tree. Read an existing completed CI run. Recording a baseline never requires a new deployment.

## Fast development checks

Use a trusted checkout on Apple silicon with Python 3, Cargo, npm and Node with `node:sqlite`. The app fixture pins [its Node version](../fixtures/quick-app/.node-version). Run from the repository root. Start with `cargo fetch --locked` if Cargo has yet to cache the Rust dependencies.

| Change | Command | Example time | What the check covers |
| --- | --- | ---: | --- |
| Runner, queue or approval | `python3 -B tools/quick_check.py` | 1.36 s | Fresh and unchanged runs, a failed assertion and edited recovery |
| Launch overhead | `python3 -B tools/quick_check.py --compare` | 3.07 s | Three successful cases on NativeBuild, Node and npm, plus CLI failure controls |
| Isolated test recovery | `python3 -B tools/quick_check.py --app --tests` | 5.11 s | One failure, one skip and todo, then six passes |
| Trusted test recovery | `python3 -B tools/quick_check.py --app --tests --in-place` | 2.62 s | Same checks in a disposable checkout |
| Vitest agreement | `python3 -B tools/quick_check.py --app --tests --in-place --compare` | 7.02 s | Match npm and direct Node on all outcomes |
| Vitest with Node caching | `python3 -B tools/quick_check.py --app --tests --in-place --compile-cache --compare` | 7.23 s | One cold and two repeat launches on each runner |
| Inline Vitest review | `python3 -B tools/quick_check.py --app --tests --in-place --compile-cache --inline` | 2.59 s | Check the plan and reply before each test run |
| Inline Vitest agreement | `python3 -B tools/quick_check.py --app --tests --in-place --compile-cache --inline --compare` | 6.77 s | Compare all three runners with matching cache settings |
| Vitest thread comparison | `python3 -B tools/quick_check.py --app --tests --in-place --compile-cache --threads --inline --compare` | 10.60 s | Same pool and cache settings on all three runners, measured on battery |
| Expanded Vitest check | `python3 -B tools/quick_check.py --app --tests --in-place --compile-cache --threads --inline --expanded --workers 4` | 2.98 s | 246 tests in 12 files, failure through recovery on mains power |
| Expanded Vitest comparison | Same command with `--compare` | 7.11 s | Match direct Node and npm using the same four-worker limit on mains power |
| Shared imports | `python3 -B tools/quick_check.py --app --tests --module-graph --in-place --compile-cache --threads --inline --workers 4` | 2.85 s | 246 tests with 42 additional modules |
| Shared imports comparison | Same command with `--compare` | 8.48 s | Check all three runners on mains power |
| [Price modules](#compare-native-vitest-imports) | Replace `--module-graph` with `--module-graph prices` in the comparison | 8.06 s | Same tests through 282 generated modules |
| Native imports | Add `--native-imports` to the price module comparison | 7.44 s | Request native ESM imports on all three runners |
| Compiler failure and recovery | `python3 -B tools/quick_check.py --app --types` | 7.08 s | Type generation, project compiler, same-size error and repair |
| Diagnostic agreement | `python3 -B tools/quick_check.py --app --types --compare` | 19.72 s | All three runners must produce the same diagnostic and exit code |
| Next.js, Vitest or TypeScript | `python3 -B tools/quick_check.py --app` | 15.88 s | Full small verification, stale approval rejection, edit and a second production build |
| Build overhead | `python3 -B tools/quick_check.py --app --compare` | 22.47 s | First and edited builds on npm and NativeBuild, with four live HTTP checks |
| Private compiler cache | `python3 -B tools/quick_check.py --app --compare --reuse-compiler` | 20.77 s | The same build comparison with a required SWC restore |
| Trusted verification | `python3 -B tools/quick_check.py --app --compare --in-place` | 44.70 s | Lint, types, tests, production build and live HTTP on all three runners, twice each |

[Example times](benchmarks.md#fast-development-checks) are individual runs on an Apple M5, measured from Python startup through cleanup with dependencies and binaries ready. The first run after changing the Rust code can include recompilation.

Each command automatically approves only its bundled fixture. Review fixture and tool changes before running. The scripts use private state and remove their workspaces. They never accept an existing application, require a project service, or connect to a client database.

### Workflow

The [seven stages](workflow-pilot.md) include a migration and restart for each group. All runners use two workers. The check compares input fingerprints, result identities and export hashes, checks that the ports closed and confirms the scheduler released its reservation. An edit changes only an HTTP assertion. The old approval must fail before execution. A fresh approval must report the intended assertion failure. The check then changes the persisted value, expected response and output hash and requires a newly verified result.

Cargo builds in debug mode by default. Use `--release` for an optimized CLI or pass `--binary target/release/nativebuild` to test an existing executable. Supplying a binary skips compilation, including detection of Rust edits. The direct and npm routes execute the same Node entry point. npm runs offline from a temporary wrapper outside the five fixture files.

### Compare CLI discovery

Save a trusted baseline release outside the build directory before changing the parser. Build both releases with the same Rust toolchain, lockfile for each revision and optimization settings. On macOS, set `BASELINE` to the saved binary and run the following checks.

```sh
cargo test --locked --bin nativebuild agent::catalog
cargo test --locked --test catalog
python3 -B -m unittest discover -s tests/agent -p test_measure.py
cargo build --locked --release
python3 -B tests/agent/measure.py cli --baseline "$BASELINE" \
  --candidate target/release/nativebuild --pairs 20
```

The [driver](../tests/agent/measure.py) alternates which binary starts first for each pair of `--help` and SQLite `inspect` calls. The proposed limit for each is the larger of 1 ms and 5% growth in median wall time. Use an even number of at least 20 pairs. The candidate then runs `capabilities --json` in fresh processes from both an empty directory and a fixture. The output must match byte for byte. Record its size, the first launch and the remaining launches separately. These checks do not time project execution or scheduler admission.

Record the exact baseline revision. If your working engine includes changes since that revision, repeat the comparison against the same engine without the new command. Keep those comparisons separate. The 1 ms sampler can miss short calls. Retain the unsampled count alongside CPU and RSS.

### Check agent route coverage

Run the [same job as CI](../tests/agent/check.sh) on Apple silicon from the repository root. Set `BASE_REVISION` to the full commit ID of a trusted target containing the previous register. Only the original H1 register supports first-time bootstrap. Apply the H2 changes after that register lands.

```sh
BASE_REVISION="$(git rev-parse main)"
export BASE_REVISION
bash tests/agent/check.sh
prior="$(mktemp)"
git show "$BASE_REVISION:tests/agent/routes.json" > "$prior"
python3 -B tests/agent/coverage.py --binary target/release/nativebuild --previous "$prior" --live-tools
python3 -B tests/agent/measure.py coverage --candidate target/release/nativebuild --previous "$prior" --runs 20
rm "$prior"
```

The standalone check uses the Python standard library and an already built command. It reads `capabilities --json` and inspects disposable SQLite, PostgreSQL, workflow, unprepared Next.js, prepared Next.js and database-enabled Next.js fixtures. Prepared copies contain only inert package metadata and entry files for discovery. The check pins an external temporary TypeScript tool root and verifies that `typecheck-fast` appears only after adding metadata for the declared compiler. The compiler reuse route requires an eligible Apple silicon macOS build. The H2 check also starts the trusted stdio server with no project enabled and captures its complete tool list. It requires no package installation, project execution, network access, guest or database process.

The [register](../tests/agent/routes.json) uses the command path as its key, followed by `::` and the flag, positional ID, session mode or fixture task where applicable. A pending row names a planned tool, skill section and owner. Its test checks the CLI inventory. A local row needs the exact reviewed explanation for parser help, version output or host-only MCP startup. A covered row needs a behavior test, an existing skill heading and an actual tool or field from the server. Pass the server's captured `tools/list` reply with `--tools FILE` and the target register with `--previous FILE` for direct checks as the integration grows. CI captures the reply directly from the candidate release. Adding a parser option requires a corresponding route in the same change. A new pending row or a covered row returning to pending fails the check.

Run [CLI discovery](#compare-cli-discovery) on the same release. The coverage probe separately times fresh Python launches through exit, including fixture inspection, validation and temporary directory removal. It excludes compilation, Rust and Python unit tests, and live project runs. Report the first launch, subsequent launches and maximum against the 30 second limit. The macOS sampler targets 5 ms across the process tree. Run the check in a clean checkout, remove a mapping from a disposable copy, confirm that the message names the missing route, then restore it and rerun.

#### Verify MCP input schemas

Feed the checker the complete, collected `tools/list` response. The server lists only common fields for larger tools. The [test client](../tests/agent/mcp_client.py) reads each full schema from `nativebuild_discover`, checks that the short listing agrees with it, and passes the full schemas on. A reply with a continuation cursor is incomplete. Keep the initial register digest fixed. For subsequent revisions, compare against the trusted target branch. A covered route cannot silently gain a new CLI effect, even when both its catalog and register change in the same commit.

The [schema checker](../tests/agent/tool_contract.py) supports closed object inputs with `additionalProperties: false`. Use a single object for one operation. For multiple actions, use `oneOf` with self-contained objects. Require a string `const` for `action` or `mode` in each branch. The register's optional `selector` identifies the branch, for example `{"action":"test","mode":"isolated-files"}`. Options inherit the command's action when they use the same tool. Shared session options must work in every mode of that action. A field in an unrelated branch cannot satisfy a route. The reverse check rejects unregistered fields, branches and additional values in mapped task or mode enumerations.

Use `dependentRequired` for dependencies and a `not` clause with the forbidden pair in `required` for conflicts. Multiple conflicts can use `anyOf` inside `not`, or `allOf`. `nativebuild_session` is one flat object. Its required `action` names the command and the catalog's flags determine the mode. The checker requires every flag of each registered mode. Project inspection and container inventory have separate closed tools, as do the project and image builds. A conflict across these boundaries is satisfied only when the opposing field is absent. A conflict within one tool needs its own schema constraint. The adapter supplies the CLI's JSON flag and handles independently authorized approvals. Neither flag is an MCP input.

Run `python3 -B -m unittest discover -s tests/agent` to exercise the 11 discovery bindings against synthetic schemas. No live mapping is promoted by this test. Run `cargo test --locked --bin nativebuild discovery_history` to verify that discovery can read one project's recorded outcomes without changing timeline files, migrating the database or reconciling the queue.

### Measure local MCP discovery

Run the [agent tests](../tests/agent/test_mcp.py) and the coverage job first. To check a second client, set `MCP_SDK` to a trusted local copy of the `@modelcontextprotocol/sdk` package with its dependencies. Use a Python environment containing tiktoken and its o200k_base vocabulary for the context check. The SDK and tokenizer are optional test dependencies.

```sh
candidate="$PWD/target/release/nativebuild"
node tests/agent/check_mcp_sdk.mjs "$candidate" "$MCP_SDK"
python3 -B tests/agent/measure.py request --candidate "$candidate" --pairs 40
python3 -B tests/agent/measure.py context --candidate "$candidate"
```

The [request probe](../tests/agent/measure_mcp.py) starts a fresh server with no root for each cold measurement. Time through the first parsed tool list. Measure closing stdin through exit separately. On one open connection compare SQLite inspection and a single changed cart file with direct calls to the same executable. Alternate order within at least 20 pairs per case. Require matching hashes, tasks and suggestions and unchanged fixture contents. Report paired p95 added time and sampled process-tree CPU and RSS. A negative delta can reflect launch noise. The limits are 100 ms p95 cold and 10 ms p95 added per call.

The context probe uses the same cart prompt without integration, with the entire entry skill, and with the skill plus the live tool list. Count the complete routine SQLite reply, including both text and structured content. Record the tokenizer, vocabulary and client. The pilot allows 2,000 added tokens before tool use and 1,000 per routine reply. Client-specific wrappers and hidden instructions require separate qualification.

### Compare queue, benchmark and preview requests

The `request` probe above also matches the queue list, scheduler status, both live-test split outcomes, the Compose fixture and a stack of 100 services against the CLI. Three more probes work in disposable copies.

```sh
python3 -B tests/agent/measure.py contention --candidate "$candidate" --pairs 20
python3 -B tests/agent/measure.py bench --candidate "$candidate" --pairs 20
python3 -B tests/agent/measure.py image --candidate "$candidate" --pairs 20
python3 -B tests/agent/measure.py container --candidate "$candidate" --pairs 20
```

`contention` holds one build in the only heavy slot while another waits. It compares the queue list, an explanation and the scheduler status, and requires the same rows and reasons. `bench` alternates batches of five syntax checks. The direct side runs `inspect` and `bench`. The MCP side includes an automated host decision. The 10 ms p95 limit applies to delivery of a finished report. Batch wall time is reported separately. The check timings come from the CLI and exclude both transports. `image` compares the inventory, plan, verification and a complete native build. It contacts no worker. `container` compares state reads, a restart and a stack cycle on a simulated Apple CLI. It takes several minutes and starts no VM. Use it for interface cost only, because the simulator dominates the wall time.

To check Apple Container through MCP, get permission to use the worker first. The check can start a Linux VM and download base images and npm packages. Start the service yourself, then restore its earlier state afterwards. Add `--pairs 20` to time matched cached builds against the 2% limit.

```sh
python3 -B tests/agent/check_image_worker.py --binary "$candidate"
```

Add `--worker docker --socket "$HOME/.docker/run/docker.sock"` to use Docker Engine instead, or `--worker buildkit` with the socket of a standalone BuildKit. This can pull base images and fill its build cache. It loads no image into Docker.

The next check runs a one-shot guest, a service, a volume, a stack with a job, and an interrupted replacement. It starts up to three small VMs and needs the same permission. It compares the guests, images and networks before and after. A failed run keeps its private folder for inspection.

```sh
python3 -B tests/agent/check_live.py --binary "$candidate"
```

The [registry check](../tests/check_registry_live.py) pushes a built image to a disposable registry on localhost, pulls the exact digest into an empty folder and boots it. It needs the same permission.

```sh
python3 -B tests/check_registry_live.py --worker apple
```

To check the installed profile in a real OpenCode client, pass a trusted executable. The check uses a throwaway home folder and calls no model.

```sh
python3 -B tests/agent/check_opencode.py --opencode "$OPENCODE"
```

To compare transfers with a direct client, pass a trusted `crane` executable. This needs no worker or VM.

```sh
python3 -B tests/measure_registry.py --crane "$CRANE" --pairs 20
```

To check **Stop when idle** and measured guest memory in the desktop app, run `python3 -B desktop/idle_live.py`. Add `--idle 600` to use the limit of the app. That run takes about 27 minutes.

### Compare agent sessions and watches

First run the live checks on a [prepared copy](#focused-vitest-check) of the public quick app. Set `prepared` to its path. Build the copy once in place first, because Next.js adds `next-env.d.ts` during its first run. The harness clones it and leaves the source unchanged. Each mode applies four edits, compares every result with a direct session, then closes one session through its handle and another by disconnecting.

```sh
python3 -B tests/agent/sessions.py --binary "$candidate" --prepared "$prepared"
python3 -B tests/agent/measure.py session --candidate "$candidate" --prepared "$prepared" --edits 24
```

The [session probe](../tests/agent/measure_sessions.py) drives a direct session and an MCP session on separate copies through the same passing edits, failed assertions and repairs. Alternate which side runs first. Time from the request through the final reply. Subtract the CLI's recorded execution from both sides and compare the p95 of the paired difference with the 10 ms limit. Equal runs of the same tests vary by more than that, so report the difference in total wall time without judging it. MCP results carry counts and no project output, so the first assertion or compiler error has no MCP timing. Use `--only` with a mode label, `watch` or `idle` to run one part. Add `--control` to compare the direct CLI with itself. If the control misses the limit, a miss over MCP is inconclusive. Record both.

The watch comparison times from the save through the result. Both watchers poll the source every 150 ms. Keep the seeded random delay before each save. A fixed alternation locks each side to one polling phase and reports a false difference. The idle check closes a warm session and samples the open connection for 60 seconds. It fails above 0.5% of one core, 32 MiB RSS or one process.

### Compare live test groups

Use the [offline SQLite fixture](../tests/live_groups.mjs) on macOS with Node 26 and Python 3. It needs no project checkout, package installation, VM or service. Run the planner tests first.

```sh
node --test tests/live_groups.test.mjs tests/replay_live_groups.test.mjs
python3 -B -m unittest discover -s tests -p test_measure_live_groups.py
python3 -B tests/measure_live_groups.py --pairs 6 > target/live-groups.jsonl
```

The [driver](../tests/measure_live_groups.py) emits one JSON line per worker count, first two and then four. Each process generates eleven SQL files in nine groups. Two groups contain a second file that consumes the first file's committed result. Worker zero commits a scenario row and writes a marker. The fixed plan assigns whole groups to the remaining workers in input order, round robin. This synthetic order deliberately gives one worker the three heaviest groups at four workers.

Each worker count starts with one fixed calibration including a clean restart and one empty-history request that must reproduce the fixed plan. Keep both outside the alternating pairs. Freeze calibration timings for the timed plan. Assign groups from longest to shortest to the worker with the least predicted work, charging worker zero for the scenario and a fresh store before assigning it any files. The [planner tests](../tests/live_groups.test.mjs) also cover a restart that would cost too much. A timed plan can leave the scenario worker idle. `history_reuses` counts paired runs where it actually took files and a measured reset was required. Missing history uses the fixed split. Incomplete or invalid timing records fail the experiment.

Report `wall_ms` from Node launch through exit, `total_ms` from planning through cleanup, `parallel_ms` through all worker exits and `serial_ms` for the final cleanup and coverage checks. Each `finish_ms` includes startup, SQL and worker cleanup. `slowest_ms` is the maximum finish time. Subtract each finish from it to get that worker's idle capacity. Summed idle time is in worker milliseconds and can exceed wall time. Compare within each pair at the same worker count, including the measured reset. Pool 10 ms process-tree samples per plan. See the [recorded comparison](benchmarks.md#reusing-the-scenario-worker).

### Compare independent jobs on three Macs

The [driver](../tests/fleet/measure.py) compares independent copies of the [two-worker SQLite fixture](workflow-pilot.md). Run it from the repository root on Apple Silicon. All three Macs need the developer tools with `/usr/bin/python3`. Build the standard release locally. The Node preparation command verifies an existing cache or downloads the pinned standalone distribution once. The measurement itself uses no package downloads.

```sh
cargo build --locked --release
python3 -B tools/prepare_workflow_node.py
python3 -B -m unittest discover -s tests/fleet
python3 -B tests/fleet/measure.py --loopback --rounds 1
```

Loopback starts three temporary workers on this Mac to check the protocol. To measure remote jobs, set `PEER_A` and `PEER_B` to two trusted Macs in `user@IPv4` form on your tailnet. Confirm their SSH host keys independently and use existing key authentication. The driver accepts two distinct numeric addresses in the shared address range. It cannot verify tailnet membership or ownership. It disables SSH configuration files, agent forwarding, interactive authentication and host-key enrollment. Never point it at untrusted machines.

```sh
python3 -B tests/fleet/measure.py --host "$PEER_A" --host "$PEER_B" --rounds 6
python3 -B tests/fleet/measure.py --host "$PEER_A" --host "$PEER_B" \
  --jobs 12 --slots 6 --rounds 6
python3 -B tests/fleet/measure.py --host "$PEER_A" --host "$PEER_B" \
  --jobs 12 --slots 6 --rounds 12 --workload cpu
python3 -B tests/fleet/measure.py --host "$PEER_A" --host "$PEER_B" \
  --jobs 12 --slots 6 --rounds 24 --workload cpu
```

Only the release executable, verified Node executable, fixture, runner and resource sampler travel over SSH. Each worker assembles the same inputs in a temporary directory. The controller accepts no arbitrary project or command. The worker checks the five reviewed inputs before creating a disposable project and approves only that copy. The `cpu` variant adds a byte-checked compression and decompression workload to both fixture workers. Each handles 96 one-MiB blocks. The `tiny` variant runs the original fixture unchanged.

The Mac starting the command is the controller. It also runs the same worker as each peer. The serial route gives the controller one slot. Local parallel uses all slots there. Distribution divides the same slots and jobs equally among the three Macs. Choose 3 or 6 slots and a multiple of that count up to 12 jobs. Each job has isolated NativeBuild state and a static one-slot scheduler. The driver controls concurrency across those independent states. There is no shared scheduler, project lock or automatic retry across hosts.

Each round runs all three routes. Six rounds cover every order once. Check identical job coverage, both test names, all seven workflow stages, the output digest, effective worker count, closed ports, original inputs and an empty queue. A failed or missing result invalidates the comparison. The worker removes its temporary directory on normal exit or end of input. The controller requires a cleanup acknowledgment from every worker for a successful report.

By default the controller opens all sessions and compresses one complete bundle while each connection consumes the available bytes. Each worker verifies the full digest and the exact file inventory before running anything from the bundle. `pack_ms` overlaps `setup_ms`. Add setup only once when `setup_includes_pack` is true.

Report the first three-job wave separately. It always uses the tiny workload. Warm batch wall time runs from dispatch until the last reply is validated, including staging, cleanup and SSH round trips. `net_saving_ms` subtracts all distributed batch times plus packaging, concurrent setup, first use and final cleanup from the sum of local parallel batch times. Positive values favor distribution. This conservatively charges even local preparation to the distributed run. Transport is included in setup and replies. The driver does not estimate a separate one-way network time.

The JSON report includes per-host job timings, process-tree CPU and RSS sampled every 5 ms, missed readings and commands without samples. These cover inspect and verify only. Report individual job extremes and the median of job medians. Concurrent peaks cannot be added to estimate host memory. Keep the report private and append anonymized results to the [benchmark history](benchmarks.md#independent-workflows-across-three-macs).

#### Reuse verified tools

Run this twice to compare the initial state with a repeat. Inspect `cache_misses` on both runs. A first run can already have hits. Omit `--runtime-cache` to bypass the cache without changing its contents.

```sh
python3 -B tests/fleet/measure.py --host "$PEER_A" --host "$PEER_B" \
  --jobs 12 --slots 6 --rounds 6 --workload cpu --runtime-cache
```

The option applies equally to the controller's worker and both peers, including in loopback mode. Each account keeps one non-executable copy of Node and one of NativeBuild in `~/Library/Caches/NativeBuildFleet-v1`. The two files take about 148 MiB with the tested binaries. Only the two tools persist. To clear them, remove those two files when no comparison is running. The next cached run will refill the missing slots.

The controller verifies the pinned Node digest and signature and hashes the local release. Workers check the bytes of each private working copy against that manifest. Missing or stale tools are transferred independently and replaced atomically after verification. Unsafe permissions, links and unexpected archive members stop the run. The fixture and sampler always travel with the job bundle.

`cache_misses`, `host_bundle_bytes` and `ready_ms` follow controller, first peer, second peer order. The byte counts cover compressed archives only, excluding bootstrap code, SSH framing and messages. The controller shares a stream among workers missing the same tools. `pack_ms` is the longest concurrent packaging time. `probe_ms` includes manifest preparation, connection and cache checks. These times overlap the reported setup. Compare [total costs](benchmarks.md#shared-runtime-policy-on-three-macs) within a run and keep diagnostics from different controllers separate.

#### Choose where to run independent jobs

Use the same [prerequisites and trusted peers](#compare-independent-jobs-on-three-macs) as the fixed comparison. The first command runs just the requested workload. The second runs a matched benchmark and always contacts both peers. To try the protocol without a network, replace both host arguments with `--loopback`. Three workers on one Mac share physical resources, so loopback cannot measure the benefit of distribution.

```sh
python3 -B tests/fleet/measure.py --host "$PEER_A" --host "$PEER_B" \
  --runtime-cache --adaptive-only --workload cpu --jobs 12 --slots 6 --rounds 12
python3 -B tests/fleet/measure.py --host "$PEER_A" --host "$PEER_B" \
  --runtime-cache --adaptive --workload cpu --jobs 12 --slots 6 --rounds 12
```

**Standalone execution.** Choose `tiny`, `cpu` or [`mixed`](#mix-typescript-builds-and-node-tests). Before opening SSH, the [planner](../tests/fleet/planner.py) compares the predicted local duration with an optimistic run at full concurrency without contention. For `tiny` and `cpu` the estimated saving across all requested batches must exceed 3.2 s with caching or 8 s without it. These are rounded estimates from [prior measurements](benchmarks.md#shared-runtime-policy-on-three-macs), including first use. A cache miss or a slow connection can cost much more. If even one local job would exceed the memory budget, the controller checks the peers regardless of estimated savings.

When the gate chooses local execution, the driver verifies the existing Node executable and runs the same disposable jobs directly. It skips SSH, packaging and the worker cache while local. The first placement can reuse the latest admission sample once if it is still within 500 ms of the start of sampling. A successful monitor read retires that sample. When the gate opens, all three sessions start and each batch can still use any subset of the hosts. Standalone runs skip control jobs and warmup. `elapsed_ms` includes admission, setup, all jobs and cleanup.

**Placement.** Each participating host measures idle logical cores over 50 ms, one-minute load and free plus inactive memory. Inactive pages can take time to reclaim. The controller subtracts sampling time from the request duration to approximate communication overhead. It waits up to 120 ms for remote readings and always waits for its own. A missing reading makes a peer ineligible for that batch. Late replies are discarded and validated before the connection is reused. A failed request invalidates the run.

| Fixture | Initial time per job | Logical cores per job | Memory per slot |
| --- | ---: | ---: | ---: |
| Tiny | 100 ms | 1 | 192 MiB |
| CPU | 300 ms | 2 | 512 MiB |

These are estimates for this fixture. Each host reserves 512 MiB before calculating its slot budget. CPU capacity starts at the measured idle cores, with a floor of one core. If the one-minute load exceeds the logical core count, the upper limit falls in proportion to the overload. Extra simultaneous jobs increase predicted duration when they exceed that capacity.

The planner checks every permitted allocation of 0, 1, 2, 3 or 6 slots per host within the total budget. It minimizes the predicted time of the last reply, accounting for job waves and communication delay. Ties favor more local work and then fewer slots. After each batch the planner averages the previous estimate with the observed cost per wave after adjusting for contention and communication. The new observation is bounded to half through twice the initial estimate. The planner learns only from its own placements in the current workload. It stores no host history on disk.

**Comparison.** `--adaptive` rotates local parallel, equal split and adaptive placement through all six orders. Controls and the initial three-job warmup keep their fixed assignments. Only adaptive placement uses the capacity limits. `decision_ms` includes measuring and selecting hosts. Batch wall also includes execution, reply validation and any wait to clear a late probe before the next control. Standalone batches can continue on responsive hosts while waiting for a late reply. Each job must still appear exactly once. An idle host has no resource observations.

The report includes `plans` in controller and peer argument order. Inspect the jobs, slots, readings, predicted time, current estimates and decision time for each batch. `adaptive_net_saving_ms` charges the full session overhead once against cumulative adaptive time and compares it with cumulative local parallel time. `net_saving_ms` does the same for the equal split. Keep the report private and record [anonymized measurements](benchmarks.md#adaptive-job-placement-on-three-macs), including losses.

#### Mix TypeScript builds and Node tests

Use [the same workflow tools and two trusted peers](#compare-independent-jobs-on-three-macs). Prepare the quick-app template on the controller using Node 26.12.1 and npm. The offline command requires the locked packages in the local npm cache. The fleet driver never installs dependencies. Check that the build and suite tests run without skips.

```sh
python3 -B tools/prepare_quick_app.py --offline
python3 -B -m unittest discover -s tests/fleet
python3 -B tests/fleet/measure.py --loopback --runtime-cache \
  --adaptive-only --background --workload mixed --jobs 3 --slots 3 --rounds 1
python3 -B tests/fleet/measure.py --host "$PEER_A" --host "$PEER_B" \
  --runtime-cache --adaptive --background --workload mixed --jobs 12 --slots 6 --rounds 24
```

The first measurement checks standalone admission on one machine. The second runs the [four-route comparison](#monitor-capacity-during-a-session). Use 12 or 24 rounds. Replace `--adaptive` with `--adaptive-only` to let the controller decide whether to contact peers before running the requested batches. The default `both` still runs just `tiny` and `cpu`.

Each batch has equal numbers of the three job types. All jobs inspect and approve a fresh project, run the seven SQLite stages with two workers and verify both named SQLite tests. The build and suite run inside the approved workflow before those stages.

| Kind | Additional work and acceptance checks | Initial estimate |
| --- | --- | ---: |
| `build` | [Generate and compile](../fixtures/fleet/build.mjs) 43 strict TypeScript modules with TypeScript 5.9.3. Check all 43 JavaScript files and 43 declarations by name and content, then verify two checkout totals with the emitted code. | 350 ms |
| `suite` | [Run 64 Node tests](../fixtures/fleet/suite.mjs) in a child process against the quick-app cart. Verify every expected test name, a successful exit and zero failures, cancellations, skips or pending tests. | 130 ms |
| `sqlite` | Run the unchanged SQLite workflow. | 80 ms |

The controller sends only the [pinned additional files](../tests/fleet/job.py) for this option. The TypeScript compiler, three declarations, license and third-party notices travel in the disposable bundle. The tool cache still holds only the CLI and Node. Each worker checks the input digests again before staging a job. A build or suite contributes evidence to the workflow output hash. The controller checks each returned digest against the expected kind for that job ID. Any mismatched, missing or duplicate result invalidates the run.

Fixed routes retain their job IDs and start longer jobs first on each host. The [mixed planner](../tests/fleet/mixplan.py) checks permitted host widths, orders jobs by estimated cost and assigns each to the earliest predicted finish. It budgets two logical cores and 512 MiB per active slot, with the same memory reserve as `cpu`. Each scheduling mode updates its own estimates per host and kind from validated inspection plus verification times. Each update averages the previous estimate with the median adjusted for contention, bounded to half through twice the initial estimate. The report includes `assignments` and `costs_ms` per decision and `by_kind` timings, resource ranges and output digests per route.

Standalone admission uses 4.1 s with cached tools, rounded from the median session overhead in the [mixed trials](benchmarks.md#mixed-typescript-builds-and-tests-across-macs). The uncached 8.5 s estimate adds 0.5 s to the earlier full bundle estimate for compiler transfer. Both are starting estimates. Record setup, first use and cleanup separately. These small independent workflows do not measure a full application build, shared project execution or npm and direct Node speed.

#### Check when to contact other Macs

Use the [mixed fixture prerequisites](#mix-typescript-builds-and-node-tests). For each session start, keep the same two trusted peers, tool cache settings, round count, slot count and monitor mode. Run automatic admission first, then repeat with the opposite control. Use `local` if automatic mode connected and `fleet` if it stayed local. Repeat with 24 rounds to test longer sessions. To require local execution without specifying any peers, use `--loopback --admission local`.

```sh
python3 -B tests/fleet/measure.py --host "$PEER_A" --host "$PEER_B" \
  --runtime-cache --adaptive-only --background --workload mixed \
  --jobs 12 --slots 6 --rounds 12 --admission auto
```

| Admission | Behavior |
| --- | --- |
| `auto` (default) | Decide before opening SSH. If work starts locally, reconsider after completing each pair of consecutive batches. |
| `local` | Stay on this Mac with the same adaptive slot limits, even if the recommendation changes. Fail if no local slot fits. |
| `fleet` | Open the three worker sessions immediately after admission. The scheduler can still place all work on one host. |

The two overrides apply only to `--adaptive-only --workload mixed`. They keep the same recommendation calculation and complete exactly the requested jobs. They run no extra control or warmup batches.

**Before SSH.** The [mixed planner](../tests/fleet/mixplan.py) estimates an ideal batch by placing longer tasks first on the next free slot at full concurrency. It compares that time with the predicted local duration. Charging at most half the ideal batch time as a saving per round limits the effect of a brief CPU spike. The limit rises to one ideal batch when local CPU or memory can sustain at most a third of the requested slots. If a positive decision depends on pressure, the controller takes two more 50 ms samples. Both the median forecast and the latest forecast must exceed the setup estimate. A current reading with no memory for a single slot requires peers in automatic mode.

**During local execution.** A switch requires two consecutive slow batches. Take the faster wall time, subtract 1.25 times the ideal batch time to allow for remote staging and communication, and cap the gain at twice the ideal time. Multiply by the number of unstarted batches. Switch only if this estimate exceeds setup. For 12 jobs and six slots, ideal time is 420 ms. With ten batches left and a 4.1 s setup estimate, both completed batches must exceed 935 ms. These limits are experimental. After a switch the controller carries forward completed results and local cost estimates. A failed connection invalidates the run without replaying completed work.

**Reading the report.** `admission.recommended_connect` is the initial recommendation and `admission.connect` records whether worker sessions were opened. `raw_saving_ms` uses the first sample. `potential_saving_ms` is the bounded forecast after any confirmation. The `readings` and `estimates_ms` arrays are in sampling order. A `promotion` record gives the switch point, two batch times, remaining forecast and initial local setup and cleanup. After a switch, top-level setup and cleanup cover the worker sessions. `elapsed_ms` includes both phases. Compare [end-to-end times](benchmarks.md#choosing-when-to-contact-other-macs) across matched sessions and check whether host load or cache state changed.

#### Verify Next.js builds across Macs

The [application driver](../tests/fleet/measure_fleet_app.py) compares independent copies of the [bundled quick app](../fixtures/quick-app/package.json). It accepts no project path, shell command or custom dependency archive. By default it runs a fixed comparison. For one route only, use [standalone application placement](#choose-where-to-run-nextjs-jobs). Ordinary CLI builds and the mixed scheduler use their existing paths.

Use the [trusted peer and tool requirements](#compare-independent-jobs-on-three-macs) and a release executable compatible with all three Macs. Prepare the quick app on the controller with Node 26.12.1, npm and the locked packages in the local npm cache. Allow space for a 128 MiB transfer per worker, extraction, independent project copies and build outputs. The controller runs three jobs concurrently during its local control. Avoid other heavy work while measuring.

```sh
cargo build --locked --release
python3 -B tools/prepare_workflow_node.py
python3 -B tools/prepare_quick_app.py --offline
python3 -B -m unittest discover -s tests/fleet
python3 -B tests/fleet/measure_fleet_app.py --loopback --runtime-cache
python3 -B tests/fleet/measure_fleet_app.py --host "$PEER_A" --host "$PEER_B" \
  --runtime-cache --rounds 2
```

**Default transfer.** The [packager](../tests/fleet/app_bundle.py) checks the source inventory, the installed dependency tree and the exact uncompressed archive against review pins before opening SSH. It sends the same prepared app to the local worker and both peers with an explicit list of runner modules. Each worker verifies the transfer digest, bounds decompression, checks the uncompressed digest before extraction, rechecks the installation and creates a local seal. A changed installation fails closed. Review the sources, lockfile, dependency bytes and archive together before updating pins. The workers use no package installation. On its own, `--runtime-cache` retains only the two [verified executables](#reuse-verified-tools). The app, dependency tree and exports are removed when the session closes.

**Work.** Loopback checks one disposable worker once. With two peers the first round runs three simultaneous jobs on the controller and then one job on each Mac. `--rounds 2` reverses the order in a second round within the same sessions. Each job starts with independent NativeBuild state and an unbuilt copy. It runs the [quick application check](../tools/quick_app.py), including two Vitest workers, all six expected assertions, a cold production build and an HTTP response from the standalone export on loopback. After editing an imported route value, it requires rejection of the old approval, a new build with restored cache and a response matching the new value. The controller [checks the evidence](../tests/fleet/app_result.py) and requires every worker to confirm cleanup.

**Timing.** Read `rounds` in execution order. Each route's `wall_ms` ends after validation of the last worker reply. Under `hosts` the local control has one group of three jobs. The split has three groups in controller and peer argument order. Job wall includes temporary copies, HTTP checks and cleanup. `measured_ms` sums the five timed CLI commands. CPU and RSS cover only those commands, sampled at 100 ms. Separate queue wait, host totals and setup resources are unavailable.

`warm_saving_ms` subtracts split batch time from local batch time across the session. Both routes use prepared workers. Each job still starts with a cold application verification. `net_saving_ms` additionally charges all session setup and cleanup to the split, including the controller's own share. Report both figures with the [benchmark history](benchmarks.md#nextjs-application-builds-across-macs). A positive saving on prepared workers alone does not establish an end-to-end benefit.

#### Reuse verified Next.js dependencies

After [preparing the app and checking the workers](#verify-nextjs-builds-across-macs), run the same command twice in separate sessions. Use the same controller, peer order, release and runtime each time. The flag also works with `--loopback` and independently of `--runtime-cache`.

```sh
python3 -B tests/fleet/measure_fleet_app.py --host "$PEER_A" --host "$PEER_B" \
  --runtime-cache --dependency-cache --rounds 2
```

The controller checks the 14 source files before connecting and sends reviewed copies in the runner bundle every session. Each worker opens its [private dependency archive](../tests/fleet/dependency_store.py) and takes an independent copy. On APFS the worker requests a copy-on-write clone from the open file descriptor. It falls back to a bounded copy across volumes or when cloning is unavailable. Neither path writes to the original archive on a hit.

The worker checks the private copy against the SHA-256 pin before extraction. It reuses open parent directories while unpacking siblings and refuses to follow links when descending into a directory. It verifies the extracted content, local installation seal and source files before accepting jobs. Build outputs, approvals and project state remain disposable.

If a regular archive is absent, stale, oversized or corrupt, the controller validates the prepared installation and packs `node_modules` once for all missing workers. Keep the offline installation available for this case. Each recipient checks the compressed transfer, bounds decompression, verifies the archive and restored files, then atomically publishes a verified copy. Unsafe ownership, permissions and links abort the run. A session with three hits skips reading the controller's installed dependency tree and skips packing and transferring it.

The cache uses one 398.4 MiB non-executable file per participating account, including the controller. Omit `--dependency-cache` to bypass it. To reclaim the space, remove only `~/Library/Caches/NativeBuildFleetDeps-v1/quick-app.tar` on the relevant Mac while workers are idle.

Read `dependency_cache.hits` and `sent_bytes` in controller and peer order. The latter counts compressed dependency bytes, excluding the runner bundle and transport framing. Only call a session cold if all three miss. `cache_ms` measures the worker's lookup and verified copy. `probe_ms` includes the round trip and, on a hit, restoration. Each `uploads` entry sums the probe and any subsequent transfer time, including restoration. On a miss `restore_ms` includes decoding and publication. `app_bytes` is the size of one staged transfer. Both it and `app_pack_ms` are zero for an all-hit session. Use `setup_ms` for elapsed setup because the workers run concurrently. Record [both sessions](benchmarks.md#verified-nextjs-dependency-reuse-across-macs) separately.

To [compare restoration changes](benchmarks.md#faster-dependency-restoration-across-macs), use two revisions of the worker with identical release binaries, source pins and populated caches on every Mac. Run two rounds per revision. Record `cache_ms` and `restore_ms` by worker, plus total setup and cleanup. Both should report three hits and zero dependency bytes. Keep the local control from each session alongside its own split timings. Controller load and power conditions can change the cost of running three local builds at once.

#### Choose where to run Next.js jobs

Use the [application prerequisites](#verify-nextjs-builds-across-macs) and [populate both caches](#reuse-verified-nextjs-dependencies) on the trusted peers first. Each standalone invocation runs one route. One round means three independent jobs. Two rounds mean two successive batches of three. The controller always uses its prepared installation, verifies the source and dependency pins in an isolated process and gives each job a disposable copy. The split runs one job per Mac. Local runs all three on the controller concurrently.

```sh
python3 -B tests/fleet/measure_fleet_app.py --host "$PEER_A" --host "$PEER_B" \
  --runtime-cache --dependency-cache --rounds 2 --admission auto
```

For matched controls, repeat with `--admission local` and `--admission fleet`, leaving both flags, peer order and rounds unchanged. Repeat all three modes with `--rounds 1` to check the smaller batch. A local control also works without peers. It never opens SSH. The fleet control overrides the timing and capacity recommendation but requires both peers and verified cache hits. A cold fleet control fails. Standalone runs never populate caches or upload missing tools or dependencies.

**Before SSH.** [The placement estimate](../tests/fleet/app_plan.py) uses the [restore trials](benchmarks.md#faster-dependency-restoration-across-macs) as starting estimates for this fixture. It budgets 14 s per local batch and 11 s per split batch plus 5.5 s of setup and cleanup per split session. Estimated capacity is the smallest of sampled idle cores, logical cores discounted by the one-minute load, and the memory budget. Each job requires two estimated cores and 896 MiB after a 512 MiB host reserve. The model scales local time below six available cores and split time below two, with slowdown capped at twice the base time. These are scheduling estimates. They do not change CLI resource checks.

Automatic placement stays local if either cache flag is absent or the controller lacks the memory estimate for one job. When a single batch justifies a connection only due to contention, a majority of three readings and the last reading must support it. Ties stay local. The same rules apply to every supported Mac.

**After contact.** Both peers report verified tool availability and capacity while the controller prepares its own copy. The revised overhead is the larger of 5.5 s and 4 s plus any startup time beyond local preparation. Each peer must have capacity for one job. Automatic probes have a five-second inventory timeout. Unavailable peers, insufficient capacity, excessive overhead or a missing tool cause local fallback before staging the runner. After staging, both peers must confirm their dependency copies. A miss closes both sessions and keeps work local. Malformed results, unsafe files and failed cleanup invalidate the run. There is no automatic retry after dispatch.

**Reporting.** `admission.connect` records the initial recommendation. `contacted` records whether SSH was attempted. `peer_decision` records any revised forecast. Read `fallback` for a declined split and `route` at the top level for the actual placement. `elapsed_ms` includes admission, setup, all jobs and cleanup. The probe overlaps `local_ready_ms`. Compare elapsed times directly within each workload. The [standalone measurements](benchmarks.md#automatic-placement-of-nextjs-jobs) include the decision errors and revisions.

#### Measure isolated Vitest sessions

Build the release CLI and run the [disposable fixture check](../tests/check_isolated_session.py) on macOS with the [quick app dependencies](#compare-approved-vitest-sessions) available offline.

```sh
cargo build --locked --release
python3 -B tests/check_isolated_session.py
target/release/nativebuild test-session . --isolated --workers 4 --file test/cart.test.mjs
```

For the last command, choose a trusted disposable project and its exact test files. Follow the [review protocol](../README.md#reuse-a-private-test-workspace). Start a new session for each batch. Time launch through the first review, each approval through its terminal event, each subsequent review, and `quit` through process exit. Report the total including final cleanup. Keep the first request, unchanged repeats and edited requests separate. Verify both reuse flags and check the session's temporary parent after exit.

Compare against the same number of independent `inspect` and `test --file` pairs. Use the same binary, Node, worker count, project, reporters and file order. Rotate the runner order. For direct Node and npm, time the equivalent Vitest command on separate disposable copies and state whether preparation and removal are timed. Confirm the same nonempty set of files, exact assertion identities, outcomes and skips in every report. Sample the live process trees and retain slower trials. See [measurements on an application](benchmarks.md#reusing-isolated-test-workspaces).

#### Split selected Vitest files

The [test driver](../tests/fleet/measure_project_tests.py) has two separate modes. Both use the release CLI and [pinned Node installation](#compare-independent-jobs-on-three-macs). Each group runs a fresh, isolated `test-files` task. Results are advisory. A failure, skipped or empty file, stale approval or incomplete report invalidates the run. There is no full-suite fallback or retry.

**Local project.** Use a disposable checkout of trusted code with dependencies already installed. Inspect it, review the command, source and approval for `tasks.test-files`, then supply that digest on stdin. The example uses three literal paths. Replace them with your own. For a single group, omit `--shards 3`.

```sh
./target/release/nativebuild inspect "$project"
python3 -B tests/fleet/measure_project_tests.py --project "$project" --approve - \
  --file test/a.test.ts --file test/b.test.ts --file test/c.test.ts \
  --shards 3 --workers 2
```

The project path must be canonical. Select up to 512 distinct regular files with simple ASCII names and a supported `.test` or `.spec` extension. The driver checks for ambiguous filters, then assigns larger files first to the group with the fewest bytes. Each group uses a separate temporary home and CLI state. A worker limit of 1–4 applies **per group**. Three groups at two workers can start six workers and pay for three isolated copies. Only use independent tests that can safely share a machine. The CLI repeats its source and approval checks. As with [individual files](#check-one-existing-test-file), project code can execute hooks and access external resources. Only the driver’s public mode accepts SSH settings.

**Time isolation.** For a separate local diagnostic, add `--stage-timings` to the project command. Use the same reviewed files and worker count as the untraced run. The driver validates one scheduler trace per test command. Check `hosts[].groups[].metrics` for these clocks.

| Field | What it measures |
| --- | --- |
| `wall_ms` | Launch through process exit, including cleanup |
| `scheduler_ms` | Exclusive preparation, admission, queue wait, execution, publication, cleanup and other CLI work |
| `stages_ms.snapshot_and_plan` and `stages_ms.modules` | Two parts of preparation, including the source snapshot and the private dependency copy |
| `stages_ms.test` | The test stage within execution |

Do not add nested stages to the scheduler total. CLI launch and exit can add time outside that total. The initial inspection has its own wall time. Compare untraced commands for speed and use [the diagnostic breakdown](benchmarks.md#isolated-application-workspaces) to identify costs.

**Public suite.** Prepare the [quick app and both peer caches](#reuse-verified-nextjs-dependencies). Use the same reviewed SSH targets and host keys as the [three-Mac workflow](#compare-independent-jobs-on-three-macs). Run each route separately.

```sh
python3 -B tests/fleet/measure_project_tests.py --public
python3 -B tests/fleet/measure_project_tests.py --public --admission fleet \
  --runtime-cache --dependency-cache --host "$PEER_A" --host "$PEER_B"
```

The public driver accepts no project, file selection, worker override or approval. It verifies the bundled sources, dependencies and ten generated files. All three groups run concurrently with two workers each. The controller either runs all three itself or keeps group 0 and sends a single fixed group number to each peer. Only the listed runner files and public sources travel to the peers. Missing tools or dependencies stop the trial before dispatch. A peer can neither request a different selection nor accept a second group.

**Read the report.** `wall_ms` includes preparation through cleanup inside the driver. `dispatch_ms` on the public routes includes per-host clones, inspection and removal of the working copies. `hosts[].test_ms` covers concurrent task execution on that host. Each inspection and task has its own wall time and process-tree CPU and RSS samples at 20 ms. Missing samples have null extrema. The JSON omits host addresses, project paths, titles, approval tokens and raw command output.

Compare each group’s file count, test count and SHA-256 digest of sorted `[relative path, full title, outcome]` lines with the **same selection** in a reference report. A single Vitest JSON report can be partitioned by filename using [the same grouping](../tests/fleet/project_selection.py) and [the same identity encoding](../tests/measure_app.py). Group digests cannot be concatenated to reproduce a whole-suite digest. The public driver checks all three groups against fixed references. For local projects, reconcile the returned evidence before comparing speed. See the [pilot results and timing boundaries](benchmarks.md#selected-tests-on-one-and-three-macs).

#### Monitor capacity during a session

Use the [same two trusted peers](#compare-independent-jobs-on-three-macs). The first command runs only the requested jobs. The second compares local parallel, equal split, on-demand placement and background placement. The last two commands measure idle sampling on the current Mac without contacting peers.

```sh
python3 -B tests/fleet/measure.py --host "$PEER_A" --host "$PEER_B" \
  --runtime-cache --adaptive-only --background --workload cpu --jobs 12 --slots 6 --rounds 12
python3 -B tests/fleet/measure.py --host "$PEER_A" --host "$PEER_B" \
  --runtime-cache --adaptive --background --workload cpu --jobs 12 --slots 6 --rounds 12
python3 -B tests/fleet/measure_idle.py --seconds 5
python3 -B tests/fleet/measure_idle.py --seconds 5 --reverse
```

**Scope.** The option starts a [monitor](../tests/fleet/monitor.py) on each participating worker during setup. It takes a 50 ms CPU sample every 200 ms and reads the same memory and load counters as on-demand placement. It retains the latest completed observation in memory. An active session can use the monitor on just one Mac when admission keeps work local. The initial local admission decision still takes a fresh sample. Worker exit stops and joins the sampler before confirming cleanup. No listener or agent remains installed.

**Freshness.** Workers attach readings to readiness and job replies. The controller refreshes old observations over the same connection between commands. One lock per channel keeps job replies and capacity messages separate. A missing or expired observation triggers a request for the latest sample. Remote readings unavailable at the decision deadline cannot receive work. The local worker can take a fresh sample if needed.

The worker measures age from the start of sampling. For job replies, the controller adds its observed round trip minus the worker's dispatch duration. For other replies it adds the full exchange time. It also adds time spent waiting on the controller. A reading older than 500 ms at selection is discarded. This uses elapsed durations on each host without requiring synchronized clocks. The 120 ms remote decision budget does not limit job execution, time waiting for an occupied channel or teardown.

**Completed work.** A reading can overlap the same batch whose completion frees the CPU. The worker uses the job's process-tree measurements to estimate the CPU time released during the overlapping part of the window. It caps the credit at two logical cores per job interval and caps the adjusted idle estimate at the host core count. Only completed commands earn credit. Memory gets no adjustment. The worker retains a bounded set of interval endpoints for deduplication and discards them as observations expire.

**Interpretation.** Four-route comparisons balance order and immediate predecessors within each block of four rounds. Use 12 or 24 rounds for complete blocks. The monitor runs throughout the comparison, including the controls. Both placement strategies learn independently. The on-demand strategy still requests new measurements for each decision. Inspect `plans` and `background_plans` for decisions and `idle_refreshes` for connection activity. Differences are background minus the named control. `background_net_saving_ms` charges total session overhead against background placement once.

The idle check starts fresh Python processes with identical imports. It waits one second before measuring each mode. Average CPU comes from process CPU time divided by measured wall time. The 10 ms sampler records low, median and peak CPU and RSS over complete intervals. It excludes controller and SSH costs. Keep raw reports private and update the [benchmark history](benchmarks.md#background-capacity-monitoring) with these limits.

### Compare CLI rebalancing

Run the [new scheduler command](../README.md#rebalance-live-test-files) on the same SQLite workload with the scenario worker reserved throughout. Run the planner tests above first. Use a trusted release executable.

```sh
cargo test --locked --test rebalance
cargo build --locked --release
python3 -B tests/measure_live_groups.py --pairs 6 --rebalance target/release/nativebuild > target/live-rebalance.jsonl
```

Both plans start the same number of workers and run the same eleven SQL files. Neither restarts the scenario worker. Calibration uses a fixed split, rounds file durations to milliseconds and uses zero estimated lane overhead. The cold control must return `no_history` and the original split. The timed process calls the Rust CLI and checks its complete assignment, scores and decision against the independent JavaScript planner before executing that assignment. The normal two-worker case has one ordinary worker and must keep the original plan.

The driver sets `route` to `rebalance` and keeps the existing `fixed` and `history` result keys. Inspect `pairs[].history.rebalance` for `reason`, `before_ms`, `after_ms` and `planning_ms`. Planning includes input encoding, launching the binary and decoding the response. The full wall clock includes the independent validation. Compare paired wall times and check `history_reuses` is zero. Keep these results separate from the [scenario reuse experiment](benchmarks.md#reusing-the-scenario-worker). See the [CLI comparison](benchmarks.md#opt-in-cli-rebalancing).

### Check Vitest worker selections

Use [the selection checker](../tests/check_rebalance_vitest.py) on a trusted disposable checkout with Vitest installed locally. It loads the project's configuration and plugins, which can run code. Apply the project's normal isolation rules. Use a copy without credentials and block network access for an offline check.

Prepare a private [version 1 request](intelligent-task-scheduler.md#opt-in-live-test-rebalancing) covering **every file in one named Vitest project**. Use exact checkout-relative paths as file IDs and a literal project name. Try the original split without `history`, then repeat with timings from an earlier successful run of that split.

```sh
python3 -B tests/check_rebalance_vitest.py "$trusted_copy" --project live < "$private_request"
```

The checker calls `target/release/nativebuild scheduler rebalance` by default. Pass `--binary PATH` to test another trusted build. It checks the decision, parallel estimates, file membership, dependency groups, scenario and serial list. It runs `vitest list --filesOnly --json` once for the full project and once per nonempty selection. An empty filter would select the whole project. A substring match that adds another worker's file fails even if the global inventory is correct. Use regular files inside the checkout. The summary contains counts and estimates only.

Discovery verifies membership. Positional filters alone cannot guarantee test execution order. Before comparing wall times, check actual per-worker JSON reports against each assignment, compare the full multiset of file paths, assertion titles and outcomes, and verify that serial work starts after the parallel workers exit. Keep the scenario worker reserved until a clean handoff has been measured. See the [offline project comparison](benchmarks.md#vitest-worker-selection-and-execution).

### Compare PostgreSQL worker handoffs

Use the [offline driver](../tests/measure_postgres_handoff.py) on macOS with a trusted release CLI, Node 26, Python 3.9 or later and PostgreSQL 18. Put `initdb` and `postgres` from the same installation on absolute `PATH` entries. Unset `PG*`, `DATABASE_URL` and `NATIVEBUILD_PGDATA`. The fixture uses `npm ci --offline --ignore-scripts` in a disposable copy with the [locked dependency tree](../fixtures/postgres-suite/package-lock.json) already in the local npm cache. It never uses an installed database service.

```sh
cargo build --locked --offline --release
node --test tests/handoff_plan.test.mjs tests/postgres_handoff.test.mjs
python3 -B -m unittest discover -s tests -p 'test*handoff*.py'
python3 -B tests/measure_postgres_handoff.py > target/pg-handoff.jsonl
```

Each trial owns one new socket-only cluster, a migrated template and four database copies. A worker commits a change and reconnects to prove it is visible. The fixed and CLI plans reserve that worker. The experimental reuse plan charges a reset before giving it more work. For a reset the driver drops the changed database, makes a fresh copy, verifies a new database identity and checks the seed and empty result table. Serial checks verify exact coverage and each database's contents before shutdown and deletion.

The first two records are calibration and planning. The three routes then run in all six orders. Use `--cycles N` for multiple sets. Only the ordinary rebalance comes from the Rust CLI. The [fixture planner](../tests/handoff_plan.mjs) can assign more work to the scenario worker if it predicts a strict improvement, otherwise it preserves the CLI split. Check `reused` in the final summary. Planning is timed separately. Compare the paired process walls, parallel times, reset and shutdown before attributing a speedup.

If `reused` is true, compare two reset methods on the **same assignments**. Use a separate output file.

```sh
python3 -B tests/measure_postgres_handoff.py --compare-retirement target/pg-handoff.jsonl > target/pg-retirement.jsonl
```

This repeats the CLI and immediate-drop controls. The third route disables connections to the old database, verifies rejection and zero remaining sessions, and opens a fresh copy under a different name. The old database remains on disk until the entire temporary cluster is removed. This depends on exclusive ownership of the disposable cluster. It cannot reset an application, external store or shared database service. See the [measured handoff costs](benchmarks.md#postgresql-worker-handoffs).

### Compare live application schedules

Use the [offline replay](benchmarks.md#replaying-project-live-test-timings) to select a split before scheduling a long project rehearsal. Freeze the original plan, dependency groups, ordinary rebalance and proposed handoff using only earlier timings. Keep the final serial files in the original order. Do not feed observations from one trial back into the next.

1. Use an approved, disposable checkout with synthetic data. Build once. Retain the pristine application output and dependencies outside the checkout. Measure that preparation separately.
2. Admit each trial through the project's normal queue. Start from the same output, clean writable directories, a fresh database and identical durability settings. Use separate loopback ports for each application. Run migrations twice to check that the second pass succeeds.
3. Time the original schedule, ordinary rebalancing and the handoff at the same concurrency. Include every additional database copy in setup. Prepare the replacement database before any scenario writes. Start its application only after checking the original worker's health, stopping all its processes and confirming its database clients have disconnected.
4. Prove the state change in the old database and its absence in the replacement. Compare migrations and schema, verify independent writable paths and reject stale files. Include that proof, application copy and readiness in handoff time. Run the final serial checks on a warm application after stopping other workers.
5. Match every file against its assignment exactly once. Compare the multiset of file and full test name pairs across reports, including status and skip counts. Require healthy applications before teardown and verify removal of the disposable services and storage. Preserve failed attempts in the history.

Report the common preparation, queue delay, worker finish times, serial checks, cleanup and elapsed time through service teardown. Sample the foreground process tree. Identify any missing VM or detached service costs. A single ordered trial per configuration is a rehearsal. Repeat in alternating order before changing defaults.

### Compare Node checks on macOS and in Docker

The [driver](../tests/measure_docker_checks.py) runs `node check.mjs` from the public SQLite fixture through three routes. NativeBuild inspects the project and runs the approved task in a private copy. `docker run --rm` starts a new container. `docker exec` uses a container that is already running. Both container routes mount the checkout read-only and have no network. The comparison requires the same Node release on both sides.

```sh
docker pull "$(sed -n 's/^FROM \([^ ]*\) AS build/\1/p' fixtures/sqlite-web/Dockerfile)"
python3 -B tests/measure_docker_checks.py --edits 24
```

Every round edits the source first and rotates the order of the routes. The second scenario starts four checks at once in separate checkouts. The first round of each scenario is discarded. Command samples cover the local process tree. VM samples cover all of Docker Desktop, including unrelated containers.

### Compare PostgreSQL on macOS and in Docker

The [driver](../tests/measure_postgres_comparison.py) compares the [NB-10 service](../src/services/postgres.rs) and a new Linux ARM64 container on the same Apple Silicon Mac. Use a trusted local Docker Desktop engine that is already running. The command creates and removes containers and anonymous volumes. It disables container networking, publishes no ports and never pulls an image. It leaves the engine running.

Use the [PostgreSQL handoff prerequisites](#compare-postgresql-worker-handoffs), an offline Cargo cache and a cached Debian `postgres:18` image with Perl. Match the exact PostgreSQL release on both sides. Unset `MIGRATION_DATABASE_URL` as well. The driver resolves the local image ID before timing. Use `--image` for another trusted local tag and `--socket` for a non-default local Docker socket.

```sh
node --test tests/postgres_comparison.test.mjs
python3 -B -m unittest discover -s tests -p 'test*comparison*.py'
python3 -B -m unittest discover -s tests -p 'test_docker*usage.py'
python3 -B tests/measure_postgres_comparison.py --pairs 4 > target/postgres-comparison.jsonl
```

Use an even pair count so both routes go first equally often. Each JSON line records a whole trial. The final line contains median clocks, paired wall differences and pooled resource samples. Compilation of the release-mode Rust test harness and the locked offline installation are outside trial timing. The optional `--direct-native` control starts the same PostgreSQL executables from Python instead of invoking the Rust service. Record it separately.

The [same Node client](../tests/postgres_transport.mjs) connects to both private Unix sockets. Docker needs a `docker exec -i` relay per connection. The [workload](../tests/postgres_comparison.mjs) migrates a fresh database, creates a template, restarts the server, verifies the template, creates four database copies and runs eleven SQL cases. It reconnects to check each worker's committed marker and rows. Reject differences in server version, encoding, locale, extensions, checksums, WAL or durability settings. Confirm readiness, isolation, restart and removal before interpreting times.

Compare `wall_ms` and `tests_ms` separately. `connections_ms` and `restart_server_ms` are included in other phases. Keep command, database and shared VM samples separate because their scopes overlap. The VM sampler requires a single Apple VM process with Docker's disk open. Report unavailable or missed readings and keep other VM workloads in mind. See the [measured comparison](benchmarks.md#postgresql-on-macos-and-in-docker).

### Replay live test timings

Use the [offline replay](../tests/replay_live_groups.mjs) to check a proposed split against a later run before scheduling another full build. It reads a private JSON document from stdin and writes aggregate timings only. The command does not start an application, test runner or service. Keep the input outside the public tree.

```sh
node tests/replay_live_groups.mjs < "$private_profile"
node tests/replay_live_groups.mjs --rebalance target/release/nativebuild < "$private_profile"
```

The second command also sends only the earlier observation and current split to the release CLI. It checks the response against the JavaScript planner and scores the returned split with the later timings. Read `rebalance.projected` for this estimate. The independent `choice` field can still select experimental scenario reuse. The CLI always reserves that worker.

Use the same anonymous file IDs in both observations. This small [test case](../tests/replay_live_groups.test.mjs) yields a 150 ms recorded total and a projected 105 ms with reuse.

```json
{
  "restart_ms": 5,
  "together": [["c", "d"]],
  "history": {
    "success": true, "passed": 6, "started_ms": 100, "ready_ms": 5,
    "scenario": "isolated", "scenario_ms": 10, "serial": ["alone"], "serial_ms": 10,
    "lanes": [{"overhead_ms": 5, "files": [["a", 30], ["b", 30], ["c", 30], ["d", 30]]}],
    "total_ms": 150
  },
  "later": {
    "success": true, "passed": 6, "started_ms": 400, "ready_ms": 5,
    "scenario": "isolated", "scenario_ms": 10, "serial": ["alone"], "serial_ms": 10,
    "lanes": [{"overhead_ms": 5, "files": [["a", 30], ["b", 30], ["c", 30], ["d", 30]]}],
    "total_ms": 150
  }
}
```

1. Pick two successful, nonoverlapping live stages with identical worker counts, file assignments and serial order. Check that the planned and reported files match exactly once and all assertions passed. Compare assertion names and outcomes locally. A changed pass count is flagged, and equal counts alone cannot establish equal coverage. Use only a verified match for a like-for-like projection.
2. Record positive integer milliseconds on a common clock. `started_ms` is the start of the live stage. `ready_ms` measures initial service startup. `total_ms` includes setup, parallel work, serial checks and cleanup. The scenario runs on a dedicated worker concurrently with the ordinary `lanes`. Record the full scenario command as `scenario_ms`. Check that all workers started together and that files on a worker ran sequentially.
3. Give each ordinary file its elapsed time plus the gap since the prior file finished. The first file gets its own elapsed time. Set `overhead_ms` to the lane wall time minus the sum of those charges. Keep the files in their original plan order after calculating costs. Use `together` for dependent groups in that order. The planner keeps them intact and excludes the serial files.
4. Supply `restart_ms` explicitly. Measure from scenario command completion through health checks, teardown and readiness of the clean successor, stopping immediately before its test command. Include preparation outside this interval if it adds time to the critical path. A proxy must be labelled. The replay separately charges a fresh test invocation using the largest ordinary lane overhead.

The [shared planner](../tests/live_plan.mjs) tries rebalancing with the scenario worker reserved and with it available after a restart. `choice` uses only earlier timings and prefers the recorded plan on ties. The replay keeps these assignments fixed while scoring the later run. It preserves time outside the parallel window. `break_even_ms` is the restart duration at which reuse ties each alternative on the later observations. A null value means no reuse or no possible saving even at zero restart cost. These projections cannot capture changes in contention, test order effects or additional setup outside the recorded window. See the [project timing replay](benchmarks.md#replaying-project-live-test-timings).

### Next.js

This route builds the release CLI unless you pass `--binary`. The [small application](../fixtures/quick-app/package.json) runs on a private copy of a locked installation. Its first setup uses the local npm cache. If packages are missing, allow an initial registry fetch with `python3 -B tools/quick_check.py --app --online`. Later runs use the validated installation under `target/quick-app/`. Installation disables lifecycle scripts. Neither the npm install nor dependency downloads belong in a build timing.

Verification runs ESLint, Next.js type generation, the project TypeScript compiler, six Vitest assertions in two files and a new production build. It starts the exported server on loopback and checks the response. It changes a TypeScript import, rejects the previous build approval, rebuilds and checks the new response. The comparison runs just the build script on both routes, checks route and asset parity, and verifies each response over HTTP. Use a volume that supports APFS copies.

To test compiler reuse on Apple silicon, run `python3 -B tools/quick_check.py --app --compare --reuse-compiler`. This comparison requires a cold SWC package on the first build and a successful private restore on the edit. Both builds must run Next.js. The check fails if the runner silently falls back or returns cached output. The general CLI can fall back to a fresh package on unsupported installations.

The three-way comparison uses a different disposable checkout for each runner. The in-place option applies only to the fixture. The command runs npm, NativeBuild and direct Node on the first input, then reverses the order on a real route edit. Each checkout retains its own compiler cache for the edit. All three use the same Node installation, two Vitest workers and a local Node compile cache. The comparison checks the six expected test identities, route and asset output, live HTTP response and unchanged source after execution. Each measured command has a 60-second timeout. The usual longer benchmark still requires a complete rotation of six orders for the edited runs.

### Compare concurrent application checks

Use the [prerequisite benchmark](../tests/measure_preflight.py) to investigate checkout contention before a long integration run. It needs the release binary, Git and the offline Next.js fixture above. A single round exercises every route. Ten rounds put every route in each position twice.

```sh
cargo build --locked --release
python3 -B tests/measure_preflight.py --rounds 1
python3 -B tests/measure_preflight.py --rounds 10 --jsonl > target/preflight.jsonl
python3 -B tests/measure_preflight.py --edits 10 --jsonl > target/preflight-edits.jsonl
```

Every route starts strict ESLint, Next.js type generation followed by TypeScript, and Vitest concurrently. Vitest uses its default fork pool, a four-worker limit and six assertions across two files. Each fresh trial starts from a new dependency copy, a clean Git repository and empty tool state. The benchmark checks the generated declarations on the reference routes, approves each NativeBuild task separately and verifies the expected passing test identities on all five routes.

With `--edits`, each route keeps its own checkout for a cold run, an unchanged warm run and the requested number of edits. Each edit changes the imported route version without changing the file size or modification time. The linked lint checkout gets the same edit. After each run the driver checks the TypeScript build information against the current source hash. NativeBuild must restore its incremental state after the cold run. The ordinary `--rounds` mode repeats fresh starts only.

| Route | What changes |
| --- | --- |
| `nativebuild` | Three isolated requests share one checkout. The static scheduler permits three jobs and two heavy jobs, including within a single repository. |
| `linked` | Only lint moves to a second Git worktree of the same commit, with its own dependency copy. Both worktrees share the repository budget. |
| `trusted` | Only Vitest switches to the separately approved `test-in-place` task on the original disposable checkout. |
| `node` | One checkout runs the same tools directly with Node. |
| `npm` | One checkout runs the corresponding package scripts with the same Node installation. |

`gate_ms` starts before dispatching the three checks and ends once all three finish and their results have been checked. NativeBuild inspection, scheduler admission, child execution and CLI cleanup are included. `with_setup_ms` adds the cost of creating the extra lint worktree and cloning dependencies for `linked`, or the cost of copying the edit to that worktree on later runs. The outer `wall_ms` and process-tree samples include the Python driver’s startup and exit. They exclude fixture preparation, worktree setup, writing edits, the post-run compiler state check and fixture disposal. CPU and RSS cover the overlapping commands under a single parent at 10 ms intervals.

Use `--jsonl` for one record per route and round, with the summary on stderr. In each NativeBuild stage, `queued_ms` is time blocked, `queue_ms` also includes admission overhead and `outside_queue_ms` subtracts only blocked time from the run command. Inspection has a separate clock. `execute_ms` is the scheduler execution phase. Stage durations overlap. Use the complete `gate_ms` to judge whether another phase could start sooner.

These [fixture results](benchmarks.md#concurrent-application-checks) cover passing prerequisites. They exclude migrations, database checks, builds, live tests and application teardown.

### Compare a single approval with separate requests

Run the [offline regression check](../tests/check_preflight.py) with the release CLI first. It covers conflicting scripts, stale and incorrect approvals, all four tool failures, a changed declaration after successful compilation, cancellation, a concurrent source edit, recovery and serial execution under restricted or disabled scheduling. It also checks that plain preflight discloses `--no-cache` and creates neither `node_modules/.vite` nor `node_modules/.vite-temp`. Configured and workspace plans keep their settings.

```sh
python3 -B tests/check_preflight.py
python3 -B tests/measure_preflight.py --workflow --edits 10 --jsonl > target/preflight-workflow.jsonl
python3 -B tests/measure_preflight.py --workflow --cached-references --edits 10 --jsonl > target/preflight-cached.jsonl
python3 -B tests/measure_preflight.py --workflow --inline --edits 10 --jsonl > target/preflight-inline.jsonl
python3 -B tests/measure_preflight.py --workflow --inline --cached-references --edits 10 --jsonl > target/preflight-inline-cached.jsonl
```

`--workflow` replaces the linked worktree control with `preflight-in-place`. The other four routes stay in the comparison. Use `--rounds 1` instead of `--edits 10` for a short functional check. Only the single-approval route runs one inspection and one CLI request. Its checks must cover all three stages, launch four tool processes and pass the same six tests without publishing a build. The driver requires overlap, the expected compiler restore state and matching TypeScript input bytes. The workflow clock includes inspection and approval. The stage clocks overlap, so use `gate_ms` to [compare completion times](benchmarks.md#single-approval-application-checks).

`stages.workflow` and `stages.typecheck` on their respective NativeBuild and direct Node routes report `typegen_ms` and `compiler_ms` separately. npm runs both tools through one script and only reports their combined duration. The workflow type check also includes the input and cache checks between the two launches.

By default, the references get a fresh temporary directory per command group. `--cached-references` gives all Node and npm commands a persistent `NODE_COMPILE_CACHE` within each disposable copy. NativeBuild uses its private compiler cache in both comparisons. The driver checks reference cache files before reuse and after each run. File counts show whether Node wrote bytecode. They cannot establish cache hits. Compare each set of [results](benchmarks.md#compiler-bytecode-in-trusted-preflight) separately.

### Measure inline preflight review

`--inline` requires `--workflow` and changes only the single-approval route. The driver validates the inspection line and replies with the digest for this disposable fixture. It still requires a fresh run, four children, the matching test identities and a current TypeScript input digest. Keep human review time separate from [these results](benchmarks.md#inline-preflight-and-disposable-lint-bytecode).

Use `gate_ms` for the whole comparison. To measure time outside the type check, subtract `stages.workflow.durations_ms.typecheck` from `gate_ms` on each row before taking the median. Lint and Vitest may overlap the type check.

The following fields appear under `stages.workflow`.

| Field | What it measures |
| --- | --- |
| `inspect_ms` | Time for separate inspection and plan validation. Zero for inline review. |
| `inline_review_ms` | Time from starting the CLI through flushing the approval reply. Only present for inline review. Already included in `wall_ms`. |
| `wall_ms` | Elapsed time of the run command, including startup and exit. |
| `total_ms` | CLI trace from entry into main through command completion. Includes any inline inspection and wait for input. |
| `prepare_ms`, `admission_ms`, `wait_ms`, `execute_ms`, `publish_ms`, `cleanup_ms`, `other_ms` | Mutually exclusive phases that sum to `total_ms`. Inspection inside the CLI contributes to `other_ms`. |
| `queued_ms` | Time blocked by the scheduler. Do not add it to the phase totals. |

### Compare preflight on a larger TypeScript project

Use the offline quick app and the release CLI. Run the failure and recovery check first. For a short comparison with direct Node and npm, add `--three-way` to `--workflow`.

```sh
python3 -B tests/check_preflight.py --type-graph
python3 -B tests/measure_preflight.py --workflow --three-way --inline --type-graph --cached-references --edits 6
```

The short comparison uses three disposable checkouts. It omits the two NativeBuild routes that approve each task separately. Six edits put each route first, second and third twice. With one cold and one warm pass, that makes 24 timed runs. Each run still executes all four tools.

For a complete series of edits, the summary pairs each NativeBuild run with the same edit in Node and npm. It prints wins and the median differences in milliseconds and percent. Negative values favor NativeBuild. Each percentage uses the reference time for that edit. With `--jsonl`, the summary goes to standard error and the rows go to standard output. Cold, warm and diagnostic runs do not count as paired edits.

To include the separate approvals, use the five-route comparison. Run it with the default reference environment and again with persistent Node bytecode.

```sh
python3 -B tests/measure_preflight.py --workflow --inline --type-graph --edits 10
python3 -B tests/measure_preflight.py --workflow --inline --type-graph --cached-references --edits 10
```

`--type-graph` adds 273 TypeScript files before timing starts. Each of 256 modules imports the version declaration that changes on every edit. Sixteen index files re-export the modules. A catalog re-exports each group. All five routes use the same files, compiler settings, lint rules and six Vitest tests. The generated modules add compiler and source validation work. Vitest does not import them.

The measurement command requires `--workflow` for this option. Use `--rounds 1` in place of `--edits 10` for a single cold pass. With `--jsonl`, check that each row reports `type_graph_modules` as 273. After every timed run, the driver checks the generated bytes and compares the compiler's recorded digests with all 273 files and the edited declaration. Keep the [larger project results](benchmarks.md#preflight-on-273-typescript-modules) separate from the small fixture.

### Separate TypeScript startup from program creation

Use the [three-way comparison](#compare-preflight-on-a-larger-typescript-project) with `--compiler-trace` to see where TypeScript spends time. Omit `--type-graph` to trace the small fixture.

```sh
python3 -B tests/measure_preflight.py --workflow --three-way --inline --type-graph --cached-references --compiler-trace --edits 6
```

The driver sets TypeScript's `generateTrace` in each disposable copy before approval. It creates a fresh directory outside the source tree for each invocation, validates the output, and deletes the raw files. With `--jsonl`, each row includes these fields under `compiler_trace`.

| Field | What it measures |
| --- | --- |
| `startup_ms` | Time from Node's time origin to TypeScript's first trace event. Includes compiler loading, configuration and trace setup. |
| `program_ms` | Duration of TypeScript's `createProgram` event. |
| `parse_ms` | Sum of `createSourceFile` durations. These overlap program creation. |
| `bind_ms`, `check_ms` | Sum of `bindSourceFile` and `checkSourceFile` durations respectively. A warm run can skip unchanged files. |
| `observed_ms` | Time from Node's time origin through the last recorded event, including startup. |
| `residual_ms` | Compiler process wall time minus `observed_ms`. Includes untraced work such as closing the trace, exit and parent wait overhead. Unavailable for npm because the script combines type generation and compilation. |

Use the [trace results](benchmarks.md#typescript-startup-and-program-creation) to locate a delay. Trace generation adds work. Omit `--compiler-trace` when measuring user-facing speed.

### Compare TypeScript dependency paths

Use the [compiler layout driver](../tests/measure_tsc_layout.py) on macOS with the prepared offline quick app. These commands call the pinned compiler directly. Redirect JSON lines to a file to see the summary in your terminal.

```sh
python3 -B tests/measure_tsc_layout.py --edits 12 > target/tsc-small.jsonl
python3 -B tests/measure_tsc_layout.py --type-graph --edits 12 > target/tsc-graph.jsonl
python3 -B tests/measure_tsc_layout.py --type-graph --diagnose --edits 6 > target/tsc-diagnostic.jsonl
```

Both disposable checkouts generate Next.js types before timing. One keeps its dependency directory. The other moves it outside the source tree and links it back. Each side runs the installed compiler with incremental state and its own Node bytecode cache. The driver alternates the order, preserves the size and timestamp of each edit, and checks a deliberate `TS2322` error and its repair. It compares all normalized input paths and versions in the build information after each pair.

Use `--diagnose` only to locate costs. The [preload](../tests/measure_tsc_fs.cjs) reads TypeScript 5.9.3 profiler marks under `--extendedDiagnostics`. Each `profile` entry reports `calls` and elapsed `ms` inside program creation. The file discovery counts cover synchronous metadata checks, directory reads and native realpath calls. They exclude earlier configuration parsing. File reads and discovery can overlap resolution. Parsing and resolution are part of program creation. Do not sum the clocks. For a wall comparison, use [the runs without the preload](benchmarks.md#compiler-dependency-layout).

### Compare a retained TypeScript compiler

Run the [experimental session comparison](../tests/measure_tsc_session.py) on the same macOS fixture. The command accepts no project path. It starts no background service.

```sh
python3 -B tests/measure_tsc_session.py --edits 24 --idle 15 > target/tsc-session.jsonl
python3 -B tests/measure_tsc_session.py --edits 12 --idle 10 --collect > target/tsc-collection.jsonl
```

The reference starts the installed `tsc` for each snapshot. The [host](../tests/tsc_session.cjs) loads TypeScript 5.9.3 once and calls its internal `executeCommandLine` entry point for each snapshot. It uses a fresh compiler host with the current working directory. Both routes use the 273-module fixture and restore only the last successful build information. Each pair must agree on compiler inputs, versions, diagnostics and exit status. The comparison ends with a failing edit and repair.

The first reply includes host startup. Later windows measure the request through the reply. The fresh command includes exit. Snapshot copies, type generation, validation and snapshot removal fall outside the timers. Use the `idle` and `exit` rows for the extra lifetime of the retained process. `--collect` includes one explicit garbage collection before each reply. Read [the session results](benchmarks.md#repeated-compilation-on-fresh-snapshots) separately from preflight. Compare [all four tools](#compare-preflight-on-a-larger-typescript-project) to assess release performance.

### Screen compiler memory settings

Use this short comparison on macOS to rule out costly settings before [comparing production verification](#compare-verification-releases). Prepare the offline quick app first. Each command runs three TypeScript hosts on separate disposable copies of the 273-module fixture. It skips Vitest and production builds.

```sh
trial=$(mktemp -d "$PWD/target/compiler-memory-XXXXXX")
python3 -B tests/measure_tsc_session.py --memory screen --edits 6 --idle 1 > "$trial/screen.jsonl"
python3 -B tests/measure_tsc_session.py --memory limits --edits 6 --idle 1 > "$trial/limits.jsonl"
```

`screen` compares the runtime default with a 2 MiB semi-space and a separate host that collects garbage before each successful reply. `limits` compares a new default host with 4 and 8 MiB semi-spaces. Use a multiple of six edits to cover all orders. Each group also checks cold and unchanged inputs, one expected error, repair and shutdown. Use `--collect` separately for the original two-runner comparison.

Compare `after_bytes` within an edit. It is the compiler's resident memory after checking the output and removing the snapshot. It can differ from either the peak during the request or the subsequent idle readings. Idle windows are sequential. The driver validates every host's bytecode cache after shutdown. [Record both comparisons separately](benchmarks.md#compiler-memory-during-production-verification).

### Compare approved preflight sessions

Use the prepared macOS quick app and a release binary. The [functional check](../tests/check_preflight_session.py) covers single-use approval, type errors and repairs, configuration and compiler changes, cancellation, serial execution, a compiler crash, idle expiry and separate one-shot state. Run it before measuring.

```sh
python3 -B tests/check_preflight_session.py --type-graph
python3 -B tests/measure_preflight_session.py --type-graph --edits 24 --idle 15 > target/preflight-session.jsonl
python3 -B tests/measure_preflight_session.py --edits 8 --idle 10 > target/preflight-small.jsonl
```

The [driver](../tests/measure_preflight_session.py) uses four disposable checkouts for direct Node, npm, inline one-shot NativeBuild and an approved session. Node and npm run ESLint, type checking and Vitest concurrently with bytecode caching enabled. NativeBuild runs lint before Vitest while Next.js type generation and TypeScript run in parallel with that sequence. The driver verifies the edited declaration in the compiler state, checks test identities and counts, and rejects queue wait. `--type-graph` adds 273 TypeScript modules. Use multiples of eight edits for complete forward and reverse order blocks.

Compare `gate_ms` by edit number. The session clock starts before `inspect` and includes the first CLI and compiler launch on the cold request. It stops at the terminal event. The other routes time their checks inside a separate Python driver. Their `wall_ms` and process-tree samples include that driver. The session sampler follows the CLI tree directly. Report both clocks and note the different process boundaries when comparing CPU and RSS.

Sum cold, unchanged warm and edited check times plus session exit for the active batch. Report idle and exit separately. Setup, edits and gaps while other routes run fall outside that total. The competitors launch fresh processes with warm caches. This comparison does not cover persistent Node watchers or a production build. See [the recorded results](benchmarks.md#approved-preflight-sessions).

### Compare preflight sessions across releases

Build both release binaries before measuring. Save the older binary as `target/preflight-previous`. Run `python3 -B tests/check_preflight_session.py --type-graph` on the current release first. It seeds a previous failure and verifies that the Vitest results file keeps its identity, timestamp and contents. Both versions must support `preflight-session`. Use the same offline quick app, compiler, Node executable and worker limit for both versions. Record any difference in result caching. The error comparison measures a TypeScript diagnostic and cannot establish the order of Vitest failures.

```sh
python3 -B tests/measure_preflight_session.py --previous target/preflight-previous --type-graph --edits 24 --idle 10 > target/paired-preflight.jsonl
python3 -B tests/measure_preflight_session_failure.py --previous target/preflight-previous --rounds 12 > target/preflight-errors.jsonl
python3 -B tests/measure_preflight_session_failure.py --previous target/preflight-previous --rounds 8 --pending-test > target/preflight-pending.jsonl
```

With `--previous` the [passing comparison](../tests/measure_preflight_session.py) gives each binary a separate checkout and state directory. It alternates the order of the two sessions and checks that each pair reviewed the same source hash. The two idle measurement windows start together after the last pair. The runner that finished first has already been idle while its peer ran. Do not use the windows to time the onset of garbage collection.

The [failure comparison](../tests/measure_preflight_session_failure.py) adds a consumer to the 273-module graph. An upstream literal changes without changing the file size or modification time. The consumer must produce exactly one `TS2322` for the new value. The next edit repairs it. Both sessions must preserve the last successful compiler state on failure, verify the repaired inputs and complete all six tests on repair. Each round alternates which binary runs first. No request may wait in the queue.

Pair rows by `phase` and `round`. The `previous` and `session` rows measure the old and current binaries. On errors, `first_error_ms` runs from inspection until the observer receives the complete diagnostic line on stderr. `wall_ms` ends after the terminal event. Subtract the former from the latter within each request to measure the remaining wait. Publish first error, remaining wait and total times separately. Both clocks include observer overhead.

`test_pending` means lint completed and Vitest had no completed result when the type check failed. The optional `--pending-test` fixture asks one test file to wait three seconds only on failing edits. It rejects a sample if Vitest did not remain pending. Use that comparison to isolate [process shutdown](benchmarks.md#returning-after-a-preflight-type-error). Keep it separate from the ordinary fixture.

### Time a compiler failure and repair

Run the [failure benchmark](../tests/measure_preflight_failure.py) with the same offline fixture and release CLI. To compare two releases, add `--previous PATH` with a second executable that supports the same workflow. The driver alternates which release goes first and gives each a separate checkout. It points both binaries at the same optional TypeScript installation during inspection. Preflight uses the project compiler in both cases.

```sh
python3 -B tests/measure_preflight_failure.py --edits 8 > target/preflight-failures.jsonl
```

After one cold pass the driver alternates a number and a string at the same declaration. File size and modification time stay fixed. Each edit needs a new inspection and approval. The driver requires one TS2322 at the edited declaration, an unchanged last good compiler state on failure, and a passing suite with updated compiler input on repair.

`first_ms` measures time until the observer sees the diagnostic on stderr. It is an upper bound and is null on successful runs. `wall_ms` covers inspection through CLI completion. Both clocks start just before inspection. Resource samples cover each CLI command, excluding the gap between them. The driver also records blocked time and child launches because a compiler failure can interrupt the test run. Keep these numbers separate from the five-route comparison.

### Compare a failed type check and repaired production build

Use this macOS comparison to measure a complete local `verify-in-place` command against sequential direct Node and npm scripts. Follow the [quick app setup](#fast-development-checks) first. Use the same Node installation for all three runners. The driver prepares the bundled app offline and creates private copies. It accepts no project path.

```sh
cargo build --release --locked
trial=$(mktemp -d "$PWD/target/recovery-XXXXXX")
python3 -B tests/measure_verify_recovery.py --rounds 6 > "$trial/repeated.jsonl"
python3 -B tests/measure_verify_recovery.py --rounds 6 --fresh > "$trial/fresh.jsonl"
```

The [driver](../tests/measure_verify_recovery.py) prints medians and win counts to stderr. Keep the JSON lines private. Check for a successful exit before using the results. Each group of six rounds uses all six runner orders. Both halves of a failure and repair pair use the same order.

- The first command runs one cold and one unchanged warm control before the six pairs. Each runner keeps its own checkout for the entire comparison.
- `--fresh` creates three new checkouts for each round. It repeats the cold and warm controls before every pair. A cold checkout has installed dependencies and no prior build, compiler or test cache. The operating system can still cache files.

Each successful command runs strict lint, Next.js type generation, TypeScript, all six Vitest tests with two workers and a standalone production build. Each failure must stop at the [expected TypeScript error](../tests/verify_type_failure.py). The edit preserves file size and modification time. The driver checks the compiler input digest, the previous build and NativeBuild's last successful compiler state. After repair it checks the exact test identities, new build ID, route manifest and public assets. It starts an isolated copy of the server and requests the route that imports the repaired file.

For each `runner` and `round`, add the `wall_ms` values for `error` and `repair` before taking the median. `first_error_ms` is part of the failed command. NativeBuild's wall time includes inspection and publication on success. Node and npm times sum the process launches for each command. Independent source checks, HTTP probes and fixture cleanup fall outside the runner clocks. Report [the two comparisons](benchmarks.md#failed-type-checks-and-repaired-production-builds) separately. Neither includes database checks or CI.

### Compare approved verification sessions

Start with the same offline quick app and release binary as [the one-shot comparison](#compare-a-failed-type-check-and-repaired-production-build). The [live check](../tests/check_verify_session.py) covers single-use approvals, compiler reuse, publication, recovery, cancellation, compiler loss and independent one-shot operation. It changes only disposable copies.

```sh
trial=$(mktemp -d "$PWD/target/verify-session-XXXXXX")
python3 -B tests/check_verify_session.py
python3 -B tests/measure_verify_recovery.py --rounds 6 --session --idle 10 > "$trial/three.jsonl"
python3 -B tests/measure_verify_recovery.py --rounds 6 --session --one-shot --idle 10 > "$trial/paired.jsonl"
```

For a shorter development check, run `python3 -B tests/measure_verify_recovery.py --session --one-shot --rounds 2 > "$trial/smoke.jsonl"`. This exercises both orders with four failures and eight successful builds, including controls. Use the longer runs for performance comparisons.

With `--session` the driver compares direct Node, npm and the experimental `verify-session` command in all six orders. Adding `--one-shot` compares the same NativeBuild binary in both modes. It alternates which runs first and accepts any positive even round count below 1,000. Use `--fresh` to start new copies and a new session for each pair. Keep the two comparisons and fresh runs separate.

The first request includes launching the session. Every request includes inspection, a fresh approval and the terminal event. Time to the first diagnostic ends when the observer reads the full expected TS2322 line. Check the command's exit status and the [required evidence for each repair](#compare-a-failed-type-check-and-repaired-production-build) before comparing the numbers.

Report `idle` and `exit` separately. Include shutdown in each session's total active time and exclude deliberate idle time. The resident compiler can consume memory while a different runner works. Each runner's process tree excludes its peers. Report the sample interval and any missing samples alongside [wall time, CPU and RSS](benchmarks.md#keeping-typescript-warm-through-production-builds).

### Compare compiler sharing during verification

On the [offline quick app](../fixtures/quick-app), run the [functional controls](../tests/check_next_compiler.py) before comparing speed. They compare the resolved configuration against the installed CLI after file changes and exercise a configuration error, a late generated route type error, recovery, cancellation, publication and the stock fallback. The disposable copies used for timing contain the original packages.

```sh
cargo build --release --locked
python3 -B tests/check_next_compiler.py
trial=$(mktemp -d "$PWD/target/shared-compiler-XXXXXX")
cp target/release/nativebuild "$trial/stock"
python3 -B tests/measure_verify_recovery.py --session --share-typescript --next-timings --rounds 6 --idle 10 --previous "$trial/stock" > "$trial/paired.jsonl"
python3 -B tests/measure_verify_recovery.py --session --share-typescript --next-timings --rounds 6 --idle 10 > "$trial/three.jsonl"
```

The first comparison runs the same build with sharing off and on. Only the candidate session receives the flag. The second runs [all six orders](#compare-approved-verification-sessions) against direct Node and npm. The driver requires a fresh review for each request and evidence of actual sharing on every successful candidate build. A fallback fails the benchmark. Earlier source errors never reach the build. Use `--session-only --share-typescript` for a single cycle. Keep the separate `--next-typescript` launcher probe disabled.

Compare first diagnostics, repairs and complete failure-and-repair cycles separately. The ten-second idle window follows the last request. The compiler's short-lived lease holder can make the detailed Next.js process split unavailable at a sampled peak. Total process-tree RSS still includes that helper. See [the recorded comparison](benchmarks.md#sharing-the-compiler-during-verification).

### Compare verification with a larger type graph

Use the [offline quick app](../fixtures/quick-app) and the [verification session controls](#compare-approved-verification-sessions). The [graph helper](../tests/verify_type_graph.py) adds 273 TypeScript files to each disposable checkout. A static route reads the catalog and checks 256 IDs and versions before returning the edited value. The driver validates the generated files and the route in the compiler's incremental state outside the timed requests. The ESLint rules and six Vitest tests stay the same.

```sh
cargo build --locked --release
python3 -B tests/check_verify_session.py --threads
trial=$(mktemp -d "$PWD/target/verify-graph-XXXXXX")
python3 -B tests/measure_verify_recovery.py --session --type-graph --share-typescript --next-timings --rounds 6 --idle 10 > "$trial/forks.jsonl"
python3 -B tests/measure_verify_recovery.py --session --type-graph --share-typescript --next-timings --rounds 6 --idle 10 --threads > "$trial/threads.jsonl"
python3 -B tests/measure_verify_recovery.py --session --type-graph --share-typescript --next-timings --rounds 6 --idle 10 --threads --share-previous --previous target/release/nativebuild > "$trial/pools.jsonl"
```

In the three-way comparisons, `--threads` selects isolated Vitest threads on all three runners. The final command compares two sessions on the same release. The previous session keeps forks and the candidate uses threads. Add `--share-previous` with `--share-typescript` to require compiler sharing in both sessions. To compare two releases using forks and shared compilers, omit `--threads` and supply the older executable with `--previous`.

The [worker check](../tests/check_verify_session.py) observes the worker process and thread identities in a separate disposable copy. The timed suites contain the original tests. Check the Vitest stage, first diagnostic, repair and complete cycle separately. See [measurements and limitations](benchmarks.md#verification-with-a-larger-typescript-graph).

### Compare expanded Vitest verification

Run the [offline preparation](#compare-approved-verification-sessions) first. Use the same release for both sides of each paired comparison. On macOS, the following commands compare four forks with four threads, two threads with four threads, and Vite with Node's native imports. The last two commands compare direct Node, npm and NativeBuild with four isolated threads, once per loader.

```sh
cargo build --locked --release
python3 -B tests/check_verify_session.py --threads
python3 -B tests/check_verify_session.py --threads --native-imports
trial=$(mktemp -d "$PWD/target/verify-expanded-XXXXXX")
compare_expanded_verification() {
  python3 -B tests/measure_verify_recovery.py --session --share-typescript --type-graph --expanded --threads --workers 4 --next-timings --rounds 6 --idle 5 "$@"
}
compare_expanded_verification --previous target/release/nativebuild --share-previous > "$trial/pools.jsonl"
compare_expanded_verification --previous target/release/nativebuild --share-previous --previous-threads --previous-workers 2 > "$trial/workers.jsonl"
compare_expanded_verification --previous target/release/nativebuild --share-previous --previous-threads --native-imports > "$trial/imports.jsonl"
compare_expanded_verification --native-imports > "$trial/native-references.jsonl"
compare_expanded_verification > "$trial/vite-references.jsonl"
```

`--expanded` installs ten additional test files and 282 imported JavaScript modules before timing. The driver requires all 246 tests across 12 files and checks their identities. `--type-graph` adds the [273-module TypeScript workload](#compare-verification-with-a-larger-type-graph). `--workers` accepts 1 through 4 and applies to every runner unless `--previous-workers` overrides the reference session. With `--previous` the reference keeps Vite. To compare loaders on the same release, use `--previous-threads --threads --native-imports`. Keep the results separate from one-shot runs.

For a separate diagnostic, measure actual thread startup and shutdown on the disposable app. Run once with each loader.

```sh
trace_verification_workers() {
  python3 -B tests/measure_verify_recovery.py --session-only --share-typescript --type-graph --expanded --threads --workers 4 --vitest-timings --rounds 6 --idle 5 "$@"
}
trace_verification_workers > "$trial/vite-trace.jsonl"
trace_verification_workers --native-imports > "$trial/native-trace.jsonl"
```

`--vitest-timings` requires `--session-only --threads`. The [probe](../tests/verify_worker_probe.py) changes only the disposable Vitest launcher and checks one complete worker lifetime per file, the effective loader, the worker limit and a fresh marker for each run. `worker_timings_ms` includes overlapping thread lifetimes. `vitest_timings_ms.to_build` already includes `recheck` and `report`. Keep instrumented results separate from the [speed comparisons](benchmarks.md#expanded-vitest-verification).

### Repeat cold verification

Use the [expanded app](#compare-expanded-vitest-verification) with installed dependencies. Keep a copy of the earlier release at `target/verify-previous` before rebuilding. To isolate concurrent startup, use a previous release that already shares both `--showConfig` and `--noEmit` and supports isolated threads. The paired comparison keeps Vite on both sides. Each three-way comparison uses native imports for all three runners. Run these sequentially.

```sh
cargo build --locked --release
python3 -B tests/check_next_compiler.py
python3 -B tests/check_compiler_preload.py
trial=$(mktemp -d "$PWD/target/cold-verify-XXXXXX")
compare_cold_verification() {
  python3 -B tests/measure_verify_recovery.py --session --fresh --share-typescript --threads --workers 4 --type-graph --expanded --next-timings --rounds 6 "$@"
}
compare_cold_verification --binary target/verify-previous --native-imports > "$trial/before.jsonl"
compare_cold_verification --previous target/verify-previous --share-previous --previous-threads > "$trial/paired.jsonl"
compare_cold_verification --native-imports > "$trial/after.jsonl"
```

`--fresh` creates new disposable checkouts and starts a new session for each round. Each round includes a cold build, an unchanged warm build, a type error, a repair and session teardown. Pair by round and phase. The untimed input inspection can warm the filesystem. Use the paired run to assess a release change. Background load can differ across three-way runs. Compare [wall times and process-tree samples](benchmarks.md#repeated-cold-verification-and-nextjs-configuration) within a run.

The [configuration check](../tests/check_next_compiler.py) compares the resolved configuration and file list with stock `tsc` after each edit. Look for `next_show_config` and `next_typescript` both set to `shared` on successful candidate requests. The [startup check](../tests/check_compiler_preload.py) blocks each process until its peer starts. It also checks generation failure, compiler loss and cancellation. With the optional scheduler disabled, only a cold shared request should report `compiler_preloaded`. For a separate diagnostic on the current release, enable the disposable worker trace.

```sh
python3 -B tests/measure_verify_recovery.py --session-only --share-typescript --threads --workers 4 --type-graph --expanded --next-timings --vitest-timings --rounds 2 > "$trial/diagnostic.jsonl"
```

`next_compiler_ms` measures each retained compiler request from dispatch through the host's reply. Both calls are part of the build. `publication_ms` measures the separate export and final checks after the build. Both are already included in wall time. In `typecheck_timings_ms`, `typegen` and `tsc` measure the initial project check. The `handoff` interval belongs to the build. The probe adds overhead and belongs outside the speed comparisons. Add `--native-imports` to this diagnostic to check the native loader after a release rebuild.

### Compare cold Vitest preparation

Use the [cold verification setup](#repeat-cold-verification) with a previous release that already overlaps TypeScript startup and supports native imports. Run the [live check](../tests/check_vitest_prime.py) before comparing. Keep the optional scheduler disabled for these measurements.

```sh
python3 -B tests/check_vitest_prime.py
trial=$(mktemp -d "$PWD/target/prime-vitest-XXXXXX")
compare_vitest_startup() {
  python3 -B tests/measure_verify_recovery.py --session --fresh --share-typescript --threads --workers 4 --native-imports --type-graph --expanded --next-timings --rounds 6 "$@"
}
compare_vitest_startup --binary target/verify-previous --reverse-order > "$trial/baseline.jsonl"
compare_vitest_startup --previous target/verify-previous --previous-threads --share-previous --prime-vitest --stage-timings > "$trial/pairs.jsonl"
compare_vitest_startup --previous target/verify-previous --previous-threads --share-previous --prime-vitest --stage-timings --reverse-order > "$trial/reversed.jsonl"
compare_vitest_startup --prime-vitest --reverse-order > "$trial/references.jsonl"
```

`--reverse-order` assigns the last round's runner order to the first round and continues backwards. It requires fresh comparison checkouts. Edits retain their original round numbers. `--stage-timings` enables the built-in NativeBuild clocks without injecting JavaScript probes. For the Vitest command use `vitest_timings_ms.vitest`. Subtract it from `stages_ms.test` for the approximate time outside the command. The source recheck and report processing also fall inside the interval between Vitest exit and build dispatch. Count each span once.

In the priming comparison both releases use native imports. Only the candidate receives `--prime-vitest`. Require `vitest_primed` only on cold candidate requests. Bytecode preparation runs inside the type generation window. Compare the entire request as well as that window and the Vitest command. The last run compares with Node and npm without extra NativeBuild timing. See [measurements and limitations](benchmarks.md#preparing-vitest-bytecode-during-type-generation).

### Time the first TypeScript error in a verification session

Use the [expanded suite](#compare-expanded-vitest-verification) with one running session per release. Save the previous binary as `target/verify-previous` before rebuilding. Both releases need to support `--prime-vitest`. This experimental option imports installed Vitest code during the first type generation.

```sh
trial=$(mktemp -d "$PWD/target/error-feedback-XXXXXX")
compare_error_feedback() {
  python3 -B tests/measure_verify_recovery.py --session --share-typescript --threads --workers 4 --native-imports --prime-vitest --type-graph --expanded --next-timings --rounds 6 "$@"
}
compare_error_feedback --previous target/verify-previous --previous-threads --share-previous --prime-previous --stage-timings > "$trial/releases.jsonl"
compare_error_feedback > "$trial/references.jsonl"
```

`--prime-previous` enables the same Vitest preparation for both binaries. Omit it to measure the effect of priming only the candidate. Each runner starts cold, repeats unchanged and processes six failing edits and six repairs. The three-way comparison covers all six runner orders. The cold and warm controls each have one observation per runner.

On macOS, `--stage-timings` adds `failed_typecheck_timings_ms` to failed session rows. Read `stages_ms.lint`, then `typegen`, `validate` and `restore` in the timing object. `dispatch_to_error` runs from compiler dispatch through receipt of the complete TS2322 line. It includes pipe delivery. `tsc` starts at the same dispatch and ends when the compiler returns. These intervals overlap and a delayed reader can receive the line after return.

Use `first_error_ms` for the whole wait through the diagnostic. Add `after_error` to get the failed request's wall time. Compare each failure with its own repair by round. An older control can lack the detailed failure clocks. The driver reports this and rejects partial series. See [measurements and limitations](benchmarks.md#first-typescript-error-in-a-running-verification-session).

### Time isolated verification with PostgreSQL

Use the [quick app](#fast-development-checks) on macOS and [PostgreSQL 18 tools](../README.md#run-a-disposable-postgresql-check) on your path. The driver installs the pinned `pg` dependencies offline in a temporary directory. If they are missing from your npm cache, first copy `fixtures/postgres-suite/package*.json` to an empty temporary directory and run `npm ci --ignore-scripts --no-audit --no-fund` there.

```sh
cargo build --release --locked
python3 -B tests/measure_database_verify.py --binary target/release/nativebuild
```

The [driver](../tests/measure_database_verify.py) adds two migrations and a database test to a disposable copy. It requires the isolated `verify-threads` plan and two workers. Each run starts a new cluster with TCP disabled. The driver checks the socket, server identity, both migration markers, the migrated route value, seven passing test identities, the HTTP response and removal of the cluster and server process.

The first JSON line covers a cold build. The second covers a route edit with warm compiler and build state. `integration_start_ms` measures from CLI launch to the first observed integration stage message. It is an upper bound on dispatch. `database_start_ms` covers cluster startup inside that stage. Add `inspect_ms` to dispatch time for the wait including review. `wall_ms` ends at CLI exit and `total_ms` includes inspection. HTTP validation and driver cleanup follow the timed command. `usage_total` pools both process trees at 20 ms intervals. Inspection can finish before the first sample. See the [database measurements](benchmarks.md#isolated-verification-with-postgresql).

Add `--failure` to run a cold pass, introduce a TypeScript error and repair it. To [compare two releases](benchmarks.md#lint-and-database-verification-after-a-type-error), set `NB_PREVIOUS` to the trusted earlier executable and run the following command.

```sh
python3 -B tests/measure_database_verify.py --failure --previous "$NB_PREVIOUS" --rounds 6
```

Each round starts with a fresh project copy and state directory per release. The driver alternates the order across phases and reverses the starting order each round. It checks matching source hashes, uses separate approvals and keeps the same Node executable. Use an even number of rounds for balanced ordering. The default is one round.

`first_error_ms` measures from CLI launch to observation of the complete TS2322 diagnostic. `first_error_with_review_ms` and `integration_start_with_review_ms` include inspection. These observations are upper bounds. The failed edit must stop before integration or publication with exit code 2. The driver checks the prior compiler state, standalone server entry, build ID and response body for changes. The repair must restore the caches, migrate a fresh database and publish the corrected response.

### Separate TypeScript loading from program creation

Use the same [cold verification fixture](#repeat-cold-verification). In the worker trace, `typegen` includes dispatch and any wait for the import reply. The project command clock excludes any work completed during generation. For compiler internals, run the [compiler probe](../tests/verify_compiler_probe.py) separately on each release.

```sh
trace_verification_compiler() {
  python3 -B tests/measure_verify_recovery.py --binary "$1" --session-only --share-typescript --threads --workers 4 --type-graph --expanded --next-timings --compiler-timings --rounds 1
}
trace_verification_compiler target/verify-previous > "$trial/compiler-before.jsonl"
trace_verification_compiler target/release/nativebuild > "$trial/compiler-after.jsonl"
```

The probe wraps the pinned TypeScript 5.9.3 entry only in a disposable copy. Every row reports `typescript_program_probe`. The cold row carries `typescript_program_ms` from the first incremental project check. Read `node_to_entry`, `load`, `loaded_to_check` and `execute` as consecutive intervals starting inside Node. Process creation falls outside those clocks. A long gap after loading can include concurrent type generation. The TypeScript counters, including `program` and `parse`, overlap inside `execute`. Do not add them together. Keep these [instrumented results](benchmarks.md#loading-typescript-during-type-generation) separate from speed comparisons.

### Compare verification releases

Keep a copy of the previous release before rebuilding. Both binaries must support `verify-session`. Use the same offline quick app, Node installation and worker count as the [session comparison](#compare-approved-verification-sessions).

```sh
trial=$(mktemp -d "$PWD/target/verify-releases-XXXXXX")
cp target/release/nativebuild "$trial/previous"
```

After changing the compiler settings, run the following in the same shell.

```sh
cargo build --release --locked
python3 -B tests/check_verify_session.py
python3 -B tests/measure_verify_recovery.py --session --previous "$trial/previous" \
  --rounds 6 --idle 5 > "$trial/releases.jsonl"
```

The [driver](../tests/measure_verify_recovery.py) alternates which release goes first. Use a positive even round count below 1,000. Each release owns its inspections, checkout, private state and compiler. `--fresh` creates new copies for each pair. The two idle windows overlap and each shutdown counts toward that release’s active total. `--one-shot` and `--previous` select different references and cannot be combined.

The driver reports median repair peaks and how many requests contributed. Session samples split `rss_bytes` into `compiler_rss_bytes` and `other_rss_bytes`. Both fields are null when the retained compiler cannot be identified, for example before its first launch. A different compiler between two approvals invalidates the run.

For a successful session request, `build_peak` reports the largest process-tree sample known to fall inside the serial build stage. The build starts no later than `wall_ms` minus its duration. It ends no earlier than the sum of all stage durations. The sampler uses only complete intervals between those bounds. A window with no qualifying sample returns null. Read the compiler and remaining RSS at the same peak. Summing separate maxima would overstate memory use. See the [paired results and sampling limits](benchmarks.md#compiler-memory-during-production-verification).

### Profile one verification session

For a quick check on macOS, use the same release CLI and offline app as the [release comparison](#compare-verification-releases). This command creates one disposable checkout, runs cold and warm controls, introduces a type error and repairs it. It checks the diagnostic, the last good export and the HTTP response from every successful build.

```sh
python3 -B tests/measure_verify_recovery.py --session-only --idle 1 > target/verify-profile.jsonl
```

The default is one edit pair. Use `--rounds` for 1 to 999 pairs and `--fresh` to repeat both controls in a new checkout per pair. Use `--session` separately for comparisons. The single session has no reference runner and cannot establish a speedup.

On the fixture, the Next.js build runs as the only direct child alongside the retained compiler. During the [bounded build window](#compare-verification-releases), `samples[].build_processes` reports the NativeBuild CLI and Next.js parent RSS, the number of live Next.js descendants, their combined RSS and the largest descendant's RSS. The largest is already included in the combined figure. Zero descendants means the sampler observed the parent alone. A missing compiler, ambiguous parent or incomplete branch yields null. The sampler uses existing process-tree reads and stores no process IDs in the report.

Read `build_peak.build_processes` for the split at the **same** sample as the tree peak. If that split is unknown, the peak remains unchanged. The summary shows how many repairs had usable readings. A 100 ms interval can miss short processes, and shared pages can count in several processes. See [measurements on the disposable app](benchmarks.md#nextjs-process-memory-during-verification).

### Time the Next.js build phases

Add `--next-timings` to the [single-session check](#profile-one-verification-session) to find which part of a production build costs the most time. The same flag works with the [matched release comparison](#compare-verification-releases) and the [Node and npm comparison](#compare-approved-verification-sessions).

```sh
python3 -B tests/measure_verify_recovery.py --session-only --next-timings > target/verify-phases.jsonl
```

The [driver](../tests/measure_verify_recovery.py) reads the disposable app's existing `.next/trace-build` after the build ID and HTTP checks, outside the timed request. The command and Next.js configuration stay the same. A failed type check stops before the build. Its row has no `next_build_ms`, even when the previous build left a trace in the checkout.

The summary prints medians for each runner’s cold, warm and repair requests. In the JSON output, `stages_ms.build` is the enclosing stage. Each successful row has a `next_build_ms` object with the following fields in milliseconds.

| Field | What it covers |
| --- | --- |
| `turbopack` | Next.js waiting for the Turbopack build |
| `typescript` | Next.js running its own TypeScript check, separate from the earlier `stages_ms.typecheck` |
| `static_check` | Collecting page data and checking which routes can be static |
| `static_generation` | Generating static pages |
| `standalone` | Writing the standalone output |
| `other_next` | Remaining time inside the Next.js build span |
| `outside_next` | Remaining stage time outside that span, including command startup and exit |

The [parser](../tests/next_build_trace.py) expects the locked Next.js 16.5.1 Turbopack trace and checks that every successful build has a fresh trace ID. It counts only the five ordered, non-overlapping spans directly under the build. Turbopack persistence can overlap TypeScript. Adding its duration would count some work twice. An invalid or missing trace fails the requested profile. The driver keeps trace identifiers in memory and writes only the timing breakdown to the new field.

The seven durations add up to the build stage within its millisecond rounding. Medians across several builds need not add up. Compare the same edits and keep the cold control separate. See [the measured phase breakdown](benchmarks.md#nextjs-build-phases-during-verification).

### Separate the two TypeScript calls inside Next.js

Use the [single-session check](#profile-one-verification-session) with the locked offline fixture on macOS. Add `--rounds 6` for repeated edits. One pair is the default.

```sh
python3 -B tests/measure_verify_recovery.py --session-only --next-typescript > target/verify-typescript.jsonl
```

This diagnostic includes [Next.js phase timings](#time-the-nextjs-build-phases). It adds two clock reads to the TypeScript launcher in the **disposable copy** of Next.js 16.5.1. The [probe](../tests/next_typescript_probe.py) verifies the launcher's checksum and the temporary checkout before writing. It leaves the prepared fixture, user projects and compiler arguments unchanged. Every row carries `next_typescript_probe: true`. The driver refuses this option in a comparison. Use the unmodified launcher with `--next-timings` to compare releases.

On each successful build, `next_typescript_ms` breaks down `next_build_ms.typescript`. Both calls start immediately before Next.js launches the compiler and end when the child closes its output streams and exits.

| Field | What it covers |
| --- | --- |
| `show_config` | Launching TypeScript with `--showConfig` and reading the resolved configuration |
| `no_emit` | A second launch with `--noEmit` to check the project using its incremental state |
| `other` | Remaining work inside the Next.js TypeScript span, including setup and parsing the configuration output |

These are elapsed times, including Node startup. Adding them to the enclosing build time would double count the work. The driver requires two successful calls in that order, both inside the same fresh span. An earlier type error ends verification before Next.js runs. Such a request has neither timing object. See [measurements for both calls](benchmarks.md#typescript-launches-inside-nextjs).

### Replay the Next.js compiler command

Use the [offline quick app](../fixtures/quick-app) on macOS to test whether a warm compiler can save time on the [second TypeScript call](#separate-the-two-typescript-calls-inside-nextjs). This [driver](../tests/measure_next_tsc.py) runs `next typegen` once. It accepts no project path, runs no production build and leaves the installed Next.js launcher unchanged.

```sh
python3 -B tests/measure_next_tsc.py --edits 6 --idle 5 > target/next-tsc.jsonl
python3 -B tests/measure_next_tsc.py --project-first --edits 24 --idle 15 > target/next-tsc-shared.jsonl
```

Both runners use the same disposable checkout and the arguments from Next.js 16.5.1 for `tsc --noEmit`. Each has a separate Node compile cache primed once with `tsc --showConfig`. The [retained host](../tests/tsc_session.cjs) loads TypeScript 5.9.3 once and invokes its command-line entry point for every check. The runner order alternates. Use an even number of edits from 2 to 100 and 0 to 120 idle seconds.

| Mode | `tsc` | `session` |
| --- | --- | --- |
| Default | Fresh Node launch through exit | Retained process through reply |
| `--project-first` | Retained project compiler, then a fresh Node child | One retained compiler runs both commands |

In the default mode, the project check prepares a successful checkpoint outside the timer. With `--project-first`, both hosts use the verification compiler’s 8 MiB V8 semi-space setting. Cold, warm and edited rows include the project check. Each runner begins with the same last successful checkpoint. The driver requires identical project output before comparing the second check. `wall_ms` sums `project_ms` and `next_ms` and excludes validation between them. The first request includes startup. Idle and shutdown have their own rows.

The next source edit starts from the project check’s checkpoint, which NativeBuild saves before tests and the production build. Cold, warm and edited rows include `next_changed_checkpoint`. It reports whether the second command changed the build information.

The final controls exercise only the second command in either mode. A late source error and a bad route in the generated validator must each produce exactly one TS2322 at the expected declaration. Repairs must succeed. The failing edits preserve file size and modification time. Both runners must agree on compiler diagnostics, exit status and the complete build information. The driver also verifies current source and validator hashes. A failed result cannot replace the last successful checkpoint.

Read [the replay results](benchmarks.md#replaying-the-nextjs-compiler-command) separately from [production verification](#compare-approved-verification-sessions). The release still runs the framework’s own compiler command.

### Focused Vitest check

Use the [locked fixture](../fixtures/quick-app) on macOS with the same prerequisites as the Next.js check. The in-place option here always uses a disposable copy. The harness never runs tests in an existing project.

```sh
python3 -B tools/quick_check.py --app --tests --in-place
python3 -B tools/quick_check.py --app --tests --in-place --compare
```

After building the current release, add `--binary target/release/nativebuild` for repeated checks when the Rust code is unchanged. This skips Cargo and [saved about 137 ms](benchmarks.md#vitest-without-a-production-build) at the paired median over six pairs. Omit `--binary` after a Rust edit to rebuild automatically.

Omit `--in-place` from either command above to exercise the default isolated test. Each runner gets the same three inputs, with a fresh temporary directory and cold Vitest caches for each input. NativeBuild obtains a new approval for every input. Two Vitest workers run the declared suite by default. The comparison rotates runner order across the three scenarios.

| Input | Required result |
| --- | --- |
| `failed` | Exit 1, exactly the empty-cart assertion fails and five tests pass |
| `skipped` | Exit 0, the empty-cart test is skipped, the multiplication test is todo and four pass |
| `fixed` | Exit 0 and all six tests pass |

The check validates file paths, titles and status against known identities. Unexpected success on the broken input, a stale report, a different skipped test or changed source fails the check. It omits lint, type checking, production output and HTTP checks. Retain the full verification for integration and release decisions.

Use `--output` with a new filename to save the `next-tests` report. The `task` and `in_place` fields identify the mode. Each entry under `rows` includes the exit code, test evidence, timings and 20 ms process-tree sampling summary. NativeBuild totals include inspection. One invocation has one observation per scenario. See [measurements and repeated comparisons](benchmarks.md#vitest-without-a-production-build).

#### Compare one Vitest file

The fixture keeps both test files in place. Each runner receives an absolute filter for `test/cart.test.mjs`. The check requires three matching assertion identities in that file and no results from `test/shipping.test.mjs`. Run the isolated check or compare repeated edits in disposable, writable copies.

```sh
python3 -B tools/quick_check.py --app --tests --single-file --compare
python3 -B tools/quick_check.py --app --tests --single-file --in-place --compile-cache --threads --inline --compare --repeat-failure 6
```

The first command includes preparation and cleanup of a private workspace on NativeBuild. The second uses a separate checkout and Node cache for each runner at the same path. Remove `--inline` to time inspection as a separate command. For the [recorded comparison](benchmarks.md#selected-vitest-files-in-a-trusted-checkout), replace `6` with `24`. Each edit needs a new approval. The harness answers the prompt only on its own disposable fixture.

The broken edit must fail exactly one test and pass two. After the failing edits, the skip check requires one pass, one skip and one todo. The repair must pass all three. The harness rejects a full-suite result, a fallback, or a stale report. The generated module graphs and native import experiment exercise different tasks.

Add `--public-assets` to [measure the cost of static files](benchmarks.md#public-assets-in-standalone-vitest-checks). This option requires `--app --tests --single-file`. To repeat the comparison, run the command below with and without `--public-assets`.

```sh
python3 -B tools/quick_check.py --app --tests --single-file --public-assets --in-place --compile-cache --threads --inline --compare --repeat-failure 24
```

Before each command the harness creates 576 unimported 1 KiB text files in 24 subdirectories of `public`. It checks their contents and directory identities before cleanup. Both operations are outside individual command times and count towards total harness time. The JSON report records `public_assets` and `public_asset_files`. All three runners still execute just the three selected assertions.

The [CLI startup and planning comparison](benchmarks.md#cli-startup-and-standalone-test-inputs) also used a separate fixture with extra scripts and SQL files. The standard command above measures the base app or public assets. For a planning comparison, create `scripts` and `migrations` only in disposable copies. Add 288 files named `scripts/part-000.mjs` through `scripts/part-287.mjs` and 288 named `migrations/part-288.sql` through `migrations/part-575.sql`. Use a numeric default export or a constant SQL select with a trailing comment padded to 1,023 bytes plus a newline. Keep the manifest unchanged. Check every file after the command and keep generation and cleanup outside the command timer.

#### Time the first failed assertion

Add `--repeat-failure` to an in-place test check. Each runner gets a second edit with the same failing assertion and a new source hash. NativeBuild requires fresh approval. The check restores only that runner’s validated Vitest file outcomes and durations for this edit. Vitest can use this history to schedule the failed file early. All tests run again. The skip and repair checks still start without Vitest history.

```sh
python3 -B tools/quick_check.py --app --tests --in-place --compare --repeat-failure
python3 -B tools/quick_check.py --app --tests --module-graph --in-place --compile-cache --threads --inline --workers 4 --compare --native-imports --repeat-failure
```

The first command checks six tests with separate inspection and the default worker pool. The second runs 246 tests and uses the same [first-failure reporter](../src/node/first_failure.mjs) on NativeBuild, direct Node and npm. Omit `--compare` for NativeBuild alone. Omit `--repeat-failure` to keep the original three scenarios.

The feedback table uses milliseconds from command launch. NativeBuild includes the inline review or adds the wall time of the separate inspection. The observer follows both output streams and handles markers split across writes. A timestamp is an upper bound on when output became available to the caller. It includes any batching by Vitest. It cannot tell when a worker threw the error. The quick check prints the table after validating all scenarios.

| Column | Meaning in the bundled fixture | Saved value on the runner row |
| --- | --- | --- |
| Title | First appearance of the empty-cart test name | `failure_timings_ms.title` |
| Assertion | Both the name and the expected and actual values have appeared | `failure_timings_ms.assertion` |
| Summary | Start of the Vitest file summary | `failure_timings_ms.summary` |
| Exit | Outer command finished | `total_ms` |

A dash in the table and `null` in JSON mean the marker was absent. The observer stores no output in the report. It times only the deliberate failures. The `repeat` row records `prior_vitest_results: true`. All exit codes, test identities and outcomes must still match. Use [repeated pairs](benchmarks.md#time-to-the-first-failed-assertion) for performance conclusions.

#### Compare repeated failing edits

Use one setup for a series of edits. This keeps fixture preparation, cold startup and recovery out of the repeated-edit medians. To try the shorter comparison, run

```sh
python3 -B tools/quick_check.py --app --tests --module-graph --in-place --compile-cache --threads --inline --workers 4 --compare --native-imports --repeat-failure 6
```

For the [recorded comparison](benchmarks.md#matched-vitest-startup-and-worker-time), replace `6` with `24`. Add `--output` with a new filename to save the rows. The number after `--repeat-failure` counts **additional** failing edits from 1 to 24. Without a number the flag still requests one. Without the flag the original failure, skip and repair checks run once apiece.

Each repeat changes a comment, requires a fresh approval and runs every test. Each runner gets only its own validated Vitest results from its immediately preceding failure. The first repeat is named `repeat`, followed by `repeat-2` and so on. The runner order rotates and reverses so that every block of six repeats uses all six orders. A partial block can give some runners more first positions.

For two or more repeats, `repeat_count` and `repeat_summary` accompany the per-runner rows. The summary includes only repeated edits.

- Exit includes any separate inspection. Assertion is the first observation of both the title and message. A missing marker on any edit leaves the runner’s aggregate assertion time unavailable.
- The median of NativeBuild time minus the reference time **on the same edit** can differ from the difference between medians. Negative values favor NativeBuild. Each reference records this distribution and the number of strictly faster NativeBuild exits under `nativebuild_minus_reference_ms`.
- At 20 or more repeats, the report adds a 95% bootstrap interval for the paired median using 5,000 resamples. Edits share cache history within the sequence. Use independent sessions on the same power source before drawing conclusions about small differences.
- CPU and RSS show low, median and peak across the pooled live process-tree samples, including separate inspections. The report counts missed intervals and commands without samples. Unobserved peaks remain unknown.

#### Measure the background index

On macOS, save a previous release with the `index` command as `$previous`. Use the same architecture and build profile for both versions. Use separate Cargo target directories when building two revisions. The driver rejects identical executables. Run the comparison from the repository root.

```sh
python3 -B tests/measure_index.py --baseline "$previous" --candidate target/release/nativebuild --groups 100 --assets --edits 24
```

The driver generates two temporary trees. Each group contains 28 modules, one re-export file and a Vitest file. Use `--groups 1`, `10` or `100` for 30, 300 or 3,000 modules. `--assets` adds 256 unchanged static files totaling 16 MiB. Add `--idle 35` to measure each listener at rest, one at a time. Use `--output` with a new private path for samples. No project code or test suite runs.

The driver alternates the order of two listeners. It atomically replaces one file with new bytes of the same length and restores the modification time. Changes accumulate across up to six groups. It checks every generation against an independent expected selection and a fresh baseline process with the same explicit changed paths. The first launch and the fresh comparison are outside the edit timer. The edit timer starts just before the atomic replacement and ends after decoding the result. Resource distributions exclude the short final wait when a full wait is available. The mean includes the last interval. See [the recorded comparison](benchmarks.md#incremental-background-index).

To compare repeated launches and full rereads, use two versions that report `files_read` and `bytes_read`.

```sh
python3 -B tests/measure_index.py --baseline "$previous" --candidate target/release/nativebuild --groups 100 --assets --edits 24 --full
```

Each pair starts a new listener per version, then changes the permissions of an enclosing directory in each temporary tree. This forces a full reread without changing any imports. Both versions must read every byte twice, parse all modules at startup and reparse none on the second scan. A fresh process checks the resulting hash. The report separates `startup` from the directory update. The operating system can cache files across launches. Measure idle cost separately with `--idle 35` on the persistent comparison. See [the full scan results](benchmarks.md#background-index-startup-and-full-scans).

#### Compare repeated successful edits

```sh
python3 -B tools/quick_check.py --app --tests --expanded --in-place --compile-cache --threads --inline --compare --repeat-success 24
```

Each runner first demonstrates a failure, a skip and todo, and a passing repair. The timed edits start after the repair. They change a fixed-width comment while keeping the same passing tests. Each edit uses only that runner’s validated prior passing Vitest scheduling hints. All tests run again. A failure, an unexpected preview or any difference in identities stops the check.

Use `--repeat-success` alone for one extra passing edit or specify 1 to 24 edits. Choose either `--repeat-success` or `--repeat-failure`. For two or more edits the report includes `repeat_count` and `repeat_summary` with wall time, process-tree CPU and RSS. Passing edits have no assertion timing. Use the same [file selection](#compare-selection-on-the-same-suite) and worker limit for every runner. See [the recorded comparison](benchmarks.md#background-index-and-successful-vitest-edits).

#### Check generated Next.js types

Use this check to measure Vitest in a checkout that already contains generated declarations. It needs no production build.

```sh
python3 -B tools/quick_check.py --app --tests --expanded --generated-types --in-place --compile-cache --threads --inline --compare --repeat-success 24
```

Each runner gets its own 2,048 declarations in 64 route folders under `.next/types/app`. The harness creates the tree once, verifies its identities and contents after each command and moves it aside for the usual source checks. It restores the same files on the next edit. The fixtures stay in disposable copies. Generation, harness validation and cleanup count toward overall work, outside the individual command clocks. NativeBuild’s own checks are part of its command time.

The option requires an expanded in-place test fixture and a Node compile cache. The report adds `generated_types` and `generated_type_files`. Omit `--generated-types` for the ordinary [passing edit comparison](#compare-repeated-successful-edits). To profile the checkout checks, repeat the generated case with `NATIVEBUILD_MEASURE_SCHEDULER=1` and inspect the [before and after clocks](#measure-vitest-with-shared-imports). Keep this diagnostic run separate from the untraced comparison.

#### Compare approved Vitest sessions

On macOS, prepare the release binary and installed quick app with `python3 -B tools/quick_check.py --app --tests` once. The following commands run offline on disposable copies of that fixture. They never accept an application path.

```sh
python3 -B tests/check_test_session.py
python3 -B tests/measure_test_session.py --edits 24 --idle 10
python3 -B tests/measure_test_session.py --edits 24 --idle 10 --reverse
python3 -B tests/measure_test_session.py --compare --edits 24 --idle 10
python3 -B tests/measure_test_session.py --compare --edits 24 --idle 10 --reverse
```

Run the functional check first. It exercises single-use approvals, a failed assertion and repair, checkout locking, invalidation, idle expiry, active cancellation, a mid-run edit and clean shutdown. The benchmark automates approval **only on the disposable fixture**. Each request includes inspection and approval through the final result. The first request includes session startup. Active totals include shutdown. They exclude deliberate idle time, other runners, setup and a separate stale approval probe in the two-runner comparison.

The default reference launches `test . --in-place --compile-cache --threads --workers 2 --approve -` once per edit. Use two edits for a smoke test. With `--compare`, the references launch the local Vitest CLI through Node and npm using the same two isolated threads, JSON report and first-failure preview. All runners use separate checkouts and Node compile caches. The five control edits exercise failure, skip and todo, recovery, an imported dependency failure and a second recovery. Each subsequent edit runs 246 tests in 12 files and checks paths, titles and outcomes.

Use 6, 12, 18 or 24 passing edits for complete runner order blocks. `--reverse` reverses the order list. `--idle` samples the retained process for 0–45 seconds after the last edit. The harness sets a 60-second command timeout for idle input. Use `--output` with a new private JSON path for raw samples. Report the [session results](benchmarks.md#approved-vitest-sessions) separately from cold commands, native watch modes and full application verification.

#### Compare warm Vitest reruns

Use the [approved session setup](#compare-approved-vitest-sessions). Run the functional check first, including file discovery and glob expansion. Then compare two retained processes.

```sh
python3 -B tests/measure_test_session.py --rerun --edits 24 --idle 10
python3 -B tests/measure_test_session.py --rerun --edits 24 --idle 10 --reverse
python3 -B tests/measure_test_session.py --rerun --timings --edits 24 --idle 0
```

To exercise a larger import graph, add `--prices` to `--rerun`. This adds 282 generated modules, including 240 individual prices. The same 246 tests run across 12 files. To reproduce the [checkout timing comparison](benchmarks.md#rechecking-approved-session-inputs), set `PREVIOUS` to the earlier release executable and run both orders. Repeat without `--prices` for the smaller graph.

```sh
python3 -B tests/measure_test_session.py --rerun --prices --edits 24 --idle 6 --timings --previous "$PREVIOUS"
python3 -B tests/measure_test_session.py --rerun --prices --edits 24 --idle 6 --timings --previous "$PREVIOUS" --reverse
```

To exercise the 256 KiB session message limit, add `--wide-inputs` alongside `--rerun --prices`. The [wide checkout comparison](benchmarks.md#compact-vitest-session-requests) adds 1,536 unimported source files. Keep the tests, imports and edits the same. The old message repeats the absolute checkout path for each input, so its size depends on the temporary directory. The harness uses equal-length checkout names for this case.

```sh
python3 -B tests/measure_test_session.py --rerun --prices --wide-inputs --edits 24 --idle 4 --timings --previous "$PREVIOUS"
python3 -B tests/measure_test_session.py --rerun --prices --wide-inputs --edits 24 --idle 4 --timings --previous "$PREVIOUS" --reverse
```

Use the following variants to [compare large worktrees](benchmarks.md#rechecking-large-vitest-worktrees). The first distributes the same 1,536 extra files across 24 directories under `src/area-*/items`. The second adds 256 more files to the flat case, bringing the checkout to 2,101 files. That crosses the former 2,048-file limit. The current CLI can send all 2,101 digests if the encoded request fits in 256 KiB. Both cases keep the same 246 tests and imported modules.

```sh
python3 -B tests/measure_test_session.py --rerun --prices --wide-inputs --nested-inputs --edits 24 --idle 4 --timings --previous "$PREVIOUS"
python3 -B tests/measure_test_session.py --rerun --prices --wide-inputs --overflow-inputs --edits 24 --idle 4 --timings --previous "$PREVIOUS"
```

Repeat each command with `--reverse`. Record the soft open-file limit from `ulimit -n` alongside the timings. Below 256 available descriptors the CLI reopens every file. For a combined file count and depth check, use both flags in the same command.

To [compare reader counts](benchmarks.md#reader-concurrency-in-approved-vitest-sessions), use a previous binary that already supports the 256 KiB request limit with more than 2,048 inputs. Run the flat `--overflow-inputs` command above, then add `--nested-inputs` for the same file count at greater depth. For a smaller control, omit both flags and set `--edits 12`. Repeat all three with `--reverse`. Keep power conditions stable across both orders. Compare paired edit time, time outside the host, peak CPU and total active time. The harness reports snapshot creation together with other untimed steps under `other`.

To [test the byte limit independently of the file count](benchmarks.md#vitest-transform-reuse-above-2048-inputs), add `--long-inputs`. This extends each generated filename by 80 ASCII bytes. The 1,845-file case now exceeds 256 KiB even without the report path and checkout prefix. Repeat with `--reverse`. Use a previous release that supports the compact request format to isolate the change in file count handling.

```sh
python3 -B tests/measure_test_session.py --rerun --prices --wide-inputs --long-inputs --edits 12 --idle 4 --timings --previous "$PREVIOUS"
```

The [reference host](../tests/vitest_rerun.mjs) starts Vitest once. For each edit it receives the exact changed paths, calls [Vitest’s file invalidation API](https://vitest.dev/api/advanced/vitest#invalidatefile) and invokes the full-suite `rerunFiles()` path used by Vitest 4.1.12. It resets the reporter start time for each report. The file set is fixed. Neither runner waits for a watcher or debounce timer. NativeBuild reviews the checkout and receives a new approval each time. Both use a fresh JSON report, the failure preview, Node compile caching, two isolated thread workers and the same suite.

Add `--previous PATH` to include an earlier NativeBuild binary that supports the same session protocol. Use a multiple of six edits with three runners. Each host has a separate checkout and state. Positive `--idle` values sample all trees simultaneously after the passing edits, then time one more edit separately. Active totals include that request and shutdown. Timing and execution of test requests remain serial.

Use `--timings` in a separate diagnostic run. It records the review interval, the CLI’s test stage counters and remaining time for each passing edit. The host interval includes NativeBuild supervision and the wait for the Vitest response. Keep [these measurements](benchmarks.md#warm-vitest-reruns) separate from fresh Node and npm launches.

For `--rerun --timings`, `summary.failure_feedback` lists `preview_ms` and `wall_ms` for each runner on `failed` and `dependency-failed`. Both clocks start at the request, including launch on the first failure. The first stops when the harness reads the complete expected assertion on standard error. This gives an upper bound on when the runner wrote the line. The second stops at the terminal reply. The harness checks the preview separately from the final report. A missing, duplicate or unexpected preview fails the check. The output omits the assertion text.

With `--previous` and timings for both releases, `summary.comparisons.previous.paired_timings_ms` reports per-edit differences for review, the supervised Vitest call, other work and total time outside that call. The outside time includes review and other work. Each comparison subtracts the previous release on the same edit before taking the median. Changes to stage boundaries can shift these numbers even when the complete request takes the same time.

#### Compare larger Vitest suites

Use `--suite-files` with `--rerun` to vary the number of test files. The default 12 files contain 246 tests. The 24 and 48 file fixtures contain 534 and 1,110 tests respectively. Each additional file contributes 24 tests, so these runs change both file count and test count. Keep `--prices` and its input variants on the 12-file fixture. Output includes `suite_files` only for larger suites.

After the [one-time macOS setup](#compare-approved-vitest-sessions), run the session check and compare the selected suite with manual warm Vitest.

```sh
python3 -B tests/check_test_session.py
python3 -B tests/measure_test_session.py --rerun --suite-files 48 --timings --edits 6 --idle 6
```

To reproduce the [heap comparison](benchmarks.md#vitest-session-heap-settings-on-larger-suites), build the current release and a separate control from the same sources and lockfile. In the disposable control copy, remove only the `.arg("--max-semi-space-size=2")` call in `src/node/session_host.rs`. Give it a separate Cargo target directory and set `DEFAULT` to the absolute path of its release binary. Check both binaries before measuring. The control appears as `previous` in the output.

```sh
python3 -B tests/check_test_session.py --binary "$DEFAULT"
for files in 12 24 48; do
  python3 -B tests/measure_test_session.py --rerun --suite-files "$files" --timings --edits 12 --idle 6 --previous "$DEFAULT"
done
for files in 48 24 12; do
  python3 -B tests/measure_test_session.py --rerun --suite-files "$files" --timings --edits 12 --idle 6 --previous "$DEFAULT" --reverse
done
```

Use a new private `--output` file for each invocation to retain the sample windows. Compare matched passing edits separately from first failure, total active time, idle RSS and the resume request. Each invocation has just one fresh request per runner. Repeat fresh launches across runner orders before drawing conclusions about startup.

#### Compare first failure ordering

After [preparing the macOS fixture](#compare-approved-vitest-sessions), run the functional check and a two-runner comparison on disposable copies.

```sh
python3 -B tests/check_test_session.py
python3 -B tests/measure_test_session.py --rerun --failure-order --edits 2 --idle 0
```

`--failure-order` enables `--timings`. Each passing edit starts a seven-request cycle. The first request changes a test and its input marker. The next three change a cart assertion to fail, edit a comment in the same failing test, then repair it. The last three change a shared import and the shipping test, edit a comment in the passing shipping test, then repair both files. The unchanged cart test fails through the shared import. Every request runs the full suite. The five initial controls stay outside those cycles.

Read `summary.failure_feedback` for individual previews and final replies. Under `summary.comparisons`, each reference has a `failure_order` section. It reports paired differences for `direct`, `direct-again`, `shared` and `shared-again`. Negative `preview_ms` means earlier feedback. Negative `wall_ms` means an earlier final reply. The ordinary passing-edit summary excludes failures and repairs. Active totals include them.

For the [three-runner comparison](benchmarks.md#first-failure-after-editing-one-test-file), set `PREVIOUS` to the release binary built before the ordering change. Run the previous checkout’s functional check on that binary. The current check also requires the new ordering behavior. Both releases must support the same session protocol and timing fields.

```sh
for files in 12 48; do
  python3 -B tests/measure_test_session.py --rerun --failure-order --suite-files "$files" --edits 6 --idle 3 --previous "$PREVIOUS"
done
for files in 48 12; do
  python3 -B tests/measure_test_session.py --rerun --failure-order --suite-files "$files" --edits 6 --idle 3 --previous "$PREVIOUS" --reverse
done
```

Seven requests per cycle rotate each kind of failure through all six runner orders. Add a unique private `--output` path to each command for process-tree samples and the time of each repair.

#### Compare directory depth at fixed path length

Use `--input-depth` with `--nested-inputs` to add 1, 2, 4 or 8 shared directories between `src` and each `area-*/items` group. Each option adds exactly 16 bytes to the relative path, including separators. This keeps the digest list the same size across depths. Omit `--long-inputs`, which tests a different limit. The benchmark records `input_depth` in both the result and its summary.

```sh
for depth in 1 2 4 8
do
  python3 -B tests/measure_test_session.py --rerun --prices --wide-inputs \
    --nested-inputs --overflow-inputs --input-depth "$depth" --timings --edits 12 --idle 0
done
```

These commands exercise 2,101 files and the same 246 tests on a fresh set of hosts for each depth. Repeat in descending depth order with `--reverse`. To compare two releases add `--previous "$PREVIOUS"` to both passes. Record the power source and open-file limit. Compare review, time outside the supervised host and complete request time. The [fixture verifier](benchmarks.md#directory-depth-and-vitest-fixture-checks) checks each directory once per pass and reads every expected file. It runs before and after each edit and after each test request. Its time contributes to total elapsed time and stays outside the runner clocks.

#### Measure Vitest host reuse

On macOS, run the usual quick check to build the release binary. The following diagnostic operates only on disposable copies of the pinned quick app. It requires the same installed fixture as the other [focused Vitest checks](#focused-vitest-check).

```sh
python3 -B tests/measure_vitest_session.py --edits 24 --idle 20
python3 -B tests/measure_vitest_session.py --edits 24 --idle 20 --reverse
```

The two API runners use the same [Vitest host](../tests/vitest_session.mjs). One starts a new process per request. The other reuses a single process until the end of the sequence. Both run all 12 files and 246 tests with two isolated thread workers. Neither API runner takes a project path or produces an approved NativeBuild result. The third runner exercises the regular CLI on the same inputs, including a deliberate stale approval attempt.

The harness first checks a failure, a skip and todo, a repair, a dependency-only failure and another repair. Each further edit changes an assertion guard and the value it reads from disk. A leaked global or stale transform fails the check. The harness verifies a fresh report and the expected paths, titles and outcomes on each request. The two API runners have different private directories and independent Node bytecode caches.

Choose 6, 12, 18 or 24 edits. Each group of six uses all six runner orders. `--reverse` reverses their order. `--idle` samples the retained process twice, after the controls and after the last edit. It defaults to zero. Use `--output` with a new private JSON path to retain the individual observations.

- `passing_edits` measures the time to a complete reply for each API request. The first request includes process startup and belongs to the controls. CLI wall time includes inline approval and exit.
- `active_ms` adds the five controls and all edit windows for each runner, including shutdown after every fresh request or once per warm session. It excludes idle observation, stale refusal, intervening runners and harness work.
- `elapsed_ms` in the output file covers the entire comparison with all three runners, setup, idle observation, verification and cleanup.
- Process-tree CPU and RSS are sampled every 10 ms. See [measurements and limitations](benchmarks.md#vitest-host-reuse) before interpreting the result.

#### Compare selection on the same suite

Keep the same 12 test files on each disposable checkout. Change only which files each command requests. Each example uses a two-worker cap, isolated threads, a private Node bytecode cache per runner and inline approval.

```sh
python3 -B tools/quick_check.py --app --tests --expanded --in-place --compile-cache --threads --inline --compare --repeat-failure 6 --selected-files 1
python3 -B tools/quick_check.py --app --tests --expanded --in-place --compile-cache --threads --inline --compare --repeat-failure 6 --selected-files 2
python3 -B tools/quick_check.py --app --tests --expanded --in-place --compile-cache --threads --inline --compare --repeat-failure 6
```

| Selection | Executed files | Assertions | Check |
| --- | --- | ---: | --- |
| `--selected-files 1` | `test/cart.test.mjs` | 3 | Advisory |
| `--selected-files 2` | Cart and `test/shipping.test.mjs` | 6 | Advisory |
| Omitted | All 12 files | 246 | Full test suite |

The first two reports include `expanded: true`, `selected_files` and `selected_paths`. The latter two fields describe the exact selection. All runners receive the same filters, worker cap and reporters within a comparison. The checker validates test identities, failure, skip, todo, recovery and the previous run’s scheduling hints. It rejects additional matches. Only the full suite on this fixture uses the early failure reporter.

Use `--selected-files` with `--expanded --in-place --compile-cache --threads` as shown. Use `--single-file` for the smaller base fixture. For the [recorded comparison](benchmarks.md#vitest-file-selection-and-first-failure-feedback), change the repeat count to 12. Compare wall time within a scope. The three scopes do different amounts of work.

#### Check an older Node cache

Run a [single-file comparison](#compare-one-vitest-file) on disposable copies with 4,096 extra bytecode cache entries.

```sh
python3 -B tools/quick_check.py --app --tests --single-file --in-place --compile-cache --threads --inline --compare --repeat-failure 6 --aged-cache
```

Each runner starts with an empty cache. After the first expected failure the harness adds 4,096 small files under a separate, unused version directory in that copy’s Node compile cache. The names are eight-digit hexadecimal values. The test file, worker limit and executed assertions stay the same. The files simulate a directory left by another runtime. Node never needs to load them.

The harness verifies the synthetic files after every subsequent command, including the skip and repair checks. Creation and validation count towards total harness time and stay outside command timings. The JSON report adds `aged_cache: true` and `aged_cache_files: 4096`. The per-command `node_compile_cache_files` includes the synthetic entries once added.

Omit `--aged-cache` to check the ordinary cache or use `--repeat-failure 24` to reproduce the [longer comparison](benchmarks.md#single-file-vitest-startup-and-cache-checks). The option requires repeated single-file tests in a trusted checkout with the compile cache and isolated threads. It only affects this fixture.

#### Compare Node bytecode caching

```sh
python3 -B tools/quick_check.py --app --tests --in-place --compile-cache
python3 -B tools/quick_check.py --app --tests --in-place --compile-cache --compare
```

These commands give each disposable copy its own `.next/cache/nativebuild-node`. Each Python invocation starts over. The failing case starts cold. The skip and repair cases retain bytecode. Vite state is still cleared between cases. The three-way check gives direct Node and npm the same cache setting as NativeBuild.

With `--compare --compile-cache`, the harness moves each disposable checkout to the same absolute path for its turn, then moves it back. The directory moves stay outside the command timer. Each runner keeps its own files and bytecode. The JSON report records `matched_checkout_path: true`. Direct Node uses a fresh private directory for both `HOME` and `TMPDIR` and the same relative report paths as the CLI child. npm keeps its offline environment and runs the declared script.

The report identifies `test-in-place-compile-cache` and sets `node_compile_cache` to true. Each row records `node_compile_cache_present` before launch and `node_compile_cache_files` afterward. The check requires regular, nonempty files in the expected directories. Those checks cannot establish whether Node reused bytecode. See the [matched edits](benchmarks.md#vitest-with-a-node-compile-cache) for repeated measurements.

#### Measure inline test review

```sh
python3 -B tools/quick_check.py --app --tests --in-place --compile-cache --inline
python3 -B tools/quick_check.py --app --tests --in-place --compile-cache --inline --compare
```

Each scenario starts a fresh NativeBuild process. It displays the inspection as one JSON line. The harness checks the generated task, checkout mode, cache setting, source hash and approval for its disposable fixture, then sends the matching digest. NativeBuild checks the snapshot independently and returns the usual two events. Omit `--compile-cache` to test the uncached path. Omit `--inline` for separate inspection and execution.

In reports with `inline: true`, NativeBuild’s `wall_ms` and `total_ms` include inspection and the reply. The separate `inspect_ms` field is zero. The same timeout and process-tree sampler cover the whole exchange. Human review time is outside this automated comparison. See the [matched release measurements](benchmarks.md#inline-vitest-review-and-startup) for uncertainty and resource use.

#### Compare isolated Vitest threads

```sh
python3 -B tools/quick_check.py --app --tests --in-place --compile-cache --threads --inline
python3 -B tools/quick_check.py --app --tests --in-place --compile-cache --threads --inline --compare
```

The focused check requires the `test-in-place-compile-cache-threads` task and its own digest. With `--compare`, all three runners use `--pool=threads --isolate`, the same worker limit and a separate Node compile cache per copy. The harness requires `pool` to equal `threads` on the inspection plan and the completed event. It also checks the same test identities, failure, skip, todo and repair as above. The saved report records `pool`, `task`, `in_place` and `node_compile_cache`.

For the fixture’s plain `vitest run` on Vitest 4.1.12, the full cached thread task now includes a first-failure preview. Inspect the new command before approving. The checker uses the same reporter on direct Node and npm. It requires the expected `NB_FAIL` line on stderr on each deliberate failure and none after a skip or repair. Selected-file checks retain the default and JSON reporters alone.

Omit `--inline` to check the separate inspection and execution path. Omit `--threads` to compare with the project’s default worker pool. Keep the machine’s power source and other work consistent when comparing timings. The [worker measurements](benchmarks.md#isolated-vitest-threads-in-a-trusted-checkout) separate first launches from edits and show both reference pools.

#### Compare Vitest worker limits

Use this check to measure how additional files affect test startup. It runs the same failure, skip, todo and repair cycle on disposable copies of the [quick app](../fixtures/quick-app).

```sh
python3 -B tools/quick_check.py --app --tests --in-place --compile-cache --threads --inline --expanded --workers 4
python3 -B tools/quick_check.py --app --tests --in-place --compile-cache --threads --inline --expanded --workers 4 --compare
```

Repeat the comparison with `--workers 2` to isolate the worker limit. The `--workers` option takes 1 to 4 and defaults to 2. Both options work independently with `--app --tests`. NativeBuild must report the requested limit. Direct Node and npm receive the same Vitest limit.

`--expanded` adds ten generated test files with 24 different price and quantity pairs each. They exercise subtotal and shipping on both sides of the free shipping threshold. The harness checks all 246 identities across 12 files, with 245 passing on failure, 244 passing alongside a skip and a todo, then 246 passing after repair. It verifies and removes the generated files before checking the original fixture. The `next-tests` report records `workers` and sets `expanded: true` for the larger suite.

The [mains-power comparison](benchmarks.md#vitest-worker-limits-and-checkout-preparation) includes memory and CPU costs. This synthetic suite imports one shared module. Keep complete application checks for integration and release decisions.

#### Measure Vitest with shared imports

Use `--module-graph` to keep the same 246 test identities and run them through additional imports. It implies `--expanded` and works with `--app --tests`. The ten generated test files each import a quote function. Each batch has its own quote, order, quantity and price modules. All batches share an item factory and a totals module that calls the original cart logic. The 42 generated source modules stay in disposable copies. The check verifies their contents after every run.

```sh
python3 -B tools/quick_check.py --app --tests --module-graph --in-place --compile-cache --threads --inline --workers 4
python3 -B tools/quick_check.py --app --tests --module-graph --in-place --compile-cache --threads --inline --workers 4 --compare
```

For a separate diagnostic pass, run the following command. Choose a new output file on each run.

```sh
NATIVEBUILD_MEASURE_SCHEDULER=1 python3 -B tools/quick_check.py --app --tests --module-graph --in-place --compile-cache --threads --inline --workers 4 --output "${TMPDIR:-/tmp}/nativebuild-vitest-timings.json"
```

The report sets `expanded` and `module_graph` to true. A traced in-place test also sets `scheduler_trace: true`. The harness prints the following clocks and saves them in `test_timings_ms` on successful NativeBuild rows. The CLI supplies the original integer nanoseconds in `details.test_timings_ns`. A failed command omits those success-only fields. With `--compare`, only NativeBuild receives the measurement setting.

| Clock | What it measures |
| --- | --- |
| `open` | Lock the checkout and check the environment, the public directory and existing output, deferring the contents of the two writable trees to `before` |
| `inputs` | Check the approved source, tool identities and environment under the lock |
| `before` | Verify checkout identity and check the contents of `.next/types` and `.next/cache/nativebuild-node` immediately before Vitest |
| `vitest` | Launch and supervise Vitest until exit |
| `after` | Validate the directory and writable output again after success |
| `recheck` | Recheck the approved source, tools and environment |
| `report` | Read and validate the private Vitest report |

The test stage starts after `open` and `inputs`. The seven clocks exclude other work such as CLI startup, approval and history writes. Use the complete wall time for [runner comparisons](benchmarks.md#checkout-checks-and-shared-vitest-imports).

#### Separate Vitest startup and exit costs

Use the same diagnostic setting with [a second failing edit](#time-the-first-failed-assertion) to capture the whole command on both failed and successful tests.

```sh
NATIVEBUILD_MEASURE_SCHEDULER=1 python3 -B tools/quick_check.py --app --tests --module-graph --in-place --compile-cache --threads --inline --workers 4 --compare --native-imports --repeat-failure
NATIVEBUILD_MEASURE_SCHEDULER=1 python3 -B tools/quick_check.py --app --tests --in-place --repeat-failure
```

The first command includes inline approval. The second runs a separate inspection. The harness prints and saves `test_window_ms` on each NativeBuild row, including expected failures. Use `--output` with a new filename to save the report.

| Field | Boundary |
| --- | --- |
| `before` | From scheduler trace start in the CLI to the Vitest execution call, including any inline review and queue wait |
| `vitest` | Launch, supervise and wait for the test process |
| `after` | From the return of that call through any rechecks, report processing, history, cleanup and final event, up to trace completion |
| `outside_trace` | Remaining parent-observed time for process startup and exit, including writing the diagnostic lines |

Together these fields sum to the test command’s `wall_ms`. Add the row’s `inspect_ms` for `total_ms`. A separate inspection never counts twice. On success, the two `vitest` values describe the same interval. The `before` and `after` fields under `test_timings_ms` cover narrower filesystem checks. Avoid summing the two reports.

For a traced in-place test that returns a child status, the CLI emits a separate stderr line prefixed with `nativebuild-test-window `. Its three nonnegative integer durations in nanoseconds must add up to the scheduler trace total. The check rejects missing, duplicate or inconsistent diagnostics. The CLI keeps stdout available for inspection and run events. Use an untraced command to [compare total time](benchmarks.md#vitest-launch-and-exit-costs).

#### Compare native Vitest imports

Use the [same shared imports](#measure-vitest-with-shared-imports) with `--module-graph`, or choose `--module-graph prices` to make loading modules a larger part of the test. The latter moves each of the 240 price values into its own statically imported ES module. All 282 generated source modules are used. The inputs, assertions and 246 test identities remain the same. The harness verifies the generated bytes before removing them. The larger fixture adds `price_modules: true` to the report.

```sh
python3 -B tools/quick_check.py --app --tests --module-graph prices --in-place --compile-cache --threads --inline --workers 4 --compare
python3 -B tools/quick_check.py --app --tests --module-graph prices --in-place --compile-cache --threads --inline --workers 4 --compare --native-imports
```

The second command requests Vitest’s experimental native ESM imports on all three runners. It uses a separate NativeBuild approval on the same source, keeps four isolated threads and records `native_imports: true`. The loader setting stays unchanged. Omit `--compare` for the NativeBuild check alone. Omit `--inline` to check a separate inspection process. Each invocation runs failure, skip plus todo and repair once. Use [repeated pairs](benchmarks.md#vitest-worker-startup-and-native-imports) for speed comparisons.

The native-import plan includes a private reporter that prints one escaped `NB_FAIL` line on stderr for the first failed case. Review the updated command and obtain a fresh approval. The preview can contain application data. Existing JSON events, default Vitest output and final report validation remain in place. The reporter limits each field to 512 UTF-16 code units. Failures before a test case or during teardown can lack a preview. Always wait for exit.

The fixture uses plain JavaScript with explicit file extensions. A project that depends on Vite transforms, aliases, plugins, mocks or custom coverage handling needs its own compatibility checks. Keep the existing project verification and release checks. The option never applies to builds, database tests, verification workflows or the default test command.

#### Measure mixed file sizes

Use `--module-graph mixed` to measure the cost of checking source files independently of how many modules Vitest imports.

```sh
python3 -B tools/quick_check.py --app --tests --module-graph mixed --in-place --compile-cache --threads --inline --workers 4 --compare --native-imports
```

All runners receive the same 42 shared modules, 246 tests and 34 additional files under `src`. The extra files total 5,760 KiB. Sixteen TypeScript files are 8 KiB each. The 18 JSON files range from 64 KiB to 2 MiB. NativeBuild includes them in source approval and checkout verification. Vitest never imports them. The harness checks their contents after each command and removes them from the disposable copies.

The report adds `mixed_inputs: true`. Omit `--compare` for NativeBuild alone or `--native-imports` for Vitest’s default module runner. This checks failure, skip plus todo and repair once. The [matched comparisons](benchmarks.md#reading-mixed-size-vitest-inputs) repeat the same edits across runners.

#### Compare flat and nested source trees

Use these two commands to check the same source files under different directory layouts.

```sh
python3 -B tools/quick_check.py --app --tests --module-graph flat --in-place --compile-cache --threads --inline --workers 4 --compare --native-imports
python3 -B tools/quick_check.py --app --tests --module-graph nested --in-place --compile-cache --threads --inline --workers 4 --compare --native-imports
```

Both commands use 42 imported modules, 246 tests and 576 additional TypeScript files of 1 KiB each. The `flat` layout puts the files directly under `src`. The `nested` layout places 24 files in each of 24 new subdirectories. The names and contents of the files match across layouts. NativeBuild checks the paths and contents for approval. Vitest never imports the extra files.

The report adds `source_layout` with the selected value. Each command checks one failure, one skip plus todo and one repair on disposable copies. Omit `--compare` for NativeBuild alone. Omit `--native-imports` for the default Vitest module runner. Compare only runners on the same layout and runtime. See the [repeated measurements](benchmarks.md#opening-files-during-directory-discovery) for timing and resource use.

The [macOS metadata comparison](benchmarks.md#batched-application-metadata-on-macos) uses both commands as integration checks. Its repeated single-file trials add the same 576 files to the base fixture and run three assertions with two workers. Keep those timings separate from the 246-test runs above.

### Focused TypeScript check

Run the [locked fixture](../fixtures/quick-app) on macOS with the same prerequisites as the Next.js check. Use `--online` only if packages are missing during initial setup.

```sh
python3 -B tools/quick_check.py --app --types
python3 -B tools/quick_check.py --app --types --compare
```

The first command runs `next typegen` and the installed project TypeScript compiler on three isolated snapshots. It starts with a valid route, assigns a boolean to a string, then fixes the assignment. Both edits preserve file size and modification time. Each edit must change the approval. Only TS2322 at the edited declaration counts as the expected failure. That failure must preserve the previous compiler state and the repaired file must produce new state. Generated files must stay outside the source checkout.

The second command rotates the starting runner on each of the three inputs. npm, direct Node and NativeBuild each get a disposable checkout, the same Node installation and a fresh temporary directory per round. Each retains its own incremental TypeScript state. The references run the fixture's `next typegen && tsc --noEmit` through npm or as two separate commands. Each round must agree on exit code and diagnostic text. The check omits lint, Vitest, the production build and HTTP verification.

Record the available CPU count and scheduler mode when comparing the [project compiler](benchmarks.md#node-startup-and-compiler-workers). With the scheduler off, NativeBuild uses eight V8 background workers for project TypeScript on Apple silicon Macs with at least ten available logical CPUs. Standalone `typecheck` disables the compiler's temporary Node bytecode cache. Application verification retains its cache settings. The npm and direct Node references keep their standard V8 settings. Use the same Node installation throughout.

The table reports one observation per scenario with 20 ms process-tree sampling. NativeBuild totals include inspection. Use `--output` with a new filename to save the `next-types` report. Its `rows` group results by `cold`, `error` and `fixed`. npm has a combined clock. Direct Node and NativeBuild report separate `typegen_ms` and `compiler_ms` values. See [times and resource use](benchmarks.md#type-generation-and-compiler-timings). Keep the full checks for integration and release decisions.

**Reading the full comparison**

With `--app --compare --in-place`, the summary also shows total typecheck, type generation and compiler wall time. The trusted comparison driver enables `NATIVEBUILD_MEASURE_SCHEDULER=1`. Its `typecheck_timings_ms` values come from the two direct commands or the successful NativeBuild verification event. npm runs a single script. Older CLIs can omit the breakdown.

The [trusted benchmark recorder](benchmarks.md#record-a-comparison) reports inspection, preparation, execution, export publication and cleanup separately for the first input and subsequent edits or unchanged inputs. It requires the complete NativeBuild phase trace, checks that durations are finite and nonnegative, and rejects traces that exceed the measured command time. The export publication clock is separate from the typecheck clock for saving compiler state. The recorder reads the timing data already captured by the driver.

To check [runner order](benchmarks.md#inspection-and-task-preparation-on-nextjs-edits), use the trusted driver with `--runs 25`. Set aside the first input. The next 24 rounds include four of each order. For each reference separately, compare NativeBuild’s total with that reference’s total in the same round. The recorder groups the paired differences by whether NativeBuild ran earlier or later. Each group has 12 pairs. A negative median favors NativeBuild. Ties stay in the denominator. A difference between groups can reflect cache state, edit order or other machine activity. Keep both groups in the overall result.

NativeBuild truncates individual stage totals to whole milliseconds. Child clocks include launch and waiting. Checkout checks outside the commands count toward the stage total. Generation validation and cache restore and publication run during type checking. The second restore (`handoff`) runs just before the production build and counts toward that stage. Each column has its own median. Subtract times within each pair before computing a median difference.

### Reading the Vitest clocks

The [three-way verification driver](#application-builds-and-tests) records the [Vitest timings](benchmarks.md#export-freshness-and-vitest-timings) from successful traced `verify-in-place` events. It converts the integer nanoseconds in `details.vitest_timings_ns` to `vitest_timings_ms` in the private report. Older reports without these clocks still work. When present, all NativeBuild verification rows must have the three clocks. The recorder rejects missing, extra or negative values, clocks on other runners and a sum that reaches the next whole millisecond above the truncated test stage.

| Clock | What it measures |
| --- | --- |
| Vitest | Launching the installed runner and waiting for it under supervision |
| Recheck | Verifying the approved source, tool identities and checkout environment after Vitest succeeds |
| Report | Reading the private JSON report and validating assertion counts and identities |
| Other | The remainder of the stage, including setup and pre-command checks |

Compute Other on each run before taking its median. The stage timer drops fractions of a millisecond, so the recorder floors a negative remainder at zero. Direct Node times the Vitest process and npm times the full script. Both references validate the report outside their stage clock. Compare the Vitest column for process time and keep the full test stage in the end-to-end comparison.

### Export and approval regressions

When changing how NativeBuild scans or publishes Next.js output, run the exporter tests. They construct temporary file trees and check both the normal export and the copy fallback on macOS. For dependency detection, the second command changes the locked Vitest version after inspection and checks that verification stops before launch.

```sh
cargo test --offline --locked --bin nativebuild node::app_build::tests
cargo test --offline --locked --test app verification_rechecks_locked_app_tools_after_inspection
```

The macOS exporter tests cover [batched validation](benchmarks.md#publishing-a-trusted-export-on-macos) of the final tree, including fallback on package aliases, hard links and mixed-case environment filenames. The tests allow a volume to use the ordinary traversal.

The [focused checks](benchmarks.md#focused-export-and-approval-checks) skip the Next.js compiler. With test binaries ready, the exporter tests took 0.25 s and the changed lockfile test took 0.52 s at the median of five repeats. Use `python3 -B tools/quick_check.py --app --compare --in-place` when you also need a live comparison on the bundled application.

### Time trusted export checks without Next.js

Use this [local benchmark](benchmarks.md#synthetic-export-checks) when changing the exporter. It needs no app installation or external services. The first call can include a release build of the test binary.

```sh
cargo test --offline --locked --release --bin nativebuild \
  node::app_build::tests::measure_in_place_verification -- --ignored --exact --nocapture
```

The test prints one initial round and six repeats in milliseconds. Compare the median of rounds 2 through 7 for `total_ms`. This is the sum of checkout inventory, four intermediate checks, the pre-build rescan and publication. Each round must reject the old output, publish an independent replacement, match all 1,000 package files and the current assets, and exclude stale assets and the compiler cache.

Each tree includes 800 cache files in one runtime subdirectory under `.next/cache/nativebuild-node`, matching the layout of the [real compiler cache](benchmarks.md#checking-the-node-cache-and-publishing-exports). Older trials placed the files directly under the cache root. Treat those as a separate workload.

The test swaps between two synthetic output trees in temporary directories. It excludes fixture setup, the swap, independent output checks and cleanup from the step timers. Use the [three-way comparison](#fast-development-checks) for real compiler timings and HTTP verification.

### Time checkout rechecks without Next.js

Use the [checkout benchmark](benchmarks.md#checkout-rechecks-on-apple-silicon) when changing source selection, approval hashes or file reads. It runs locally without a Node installation. Run `cargo fetch --locked` once if the Rust dependencies have changed.

```sh
cargo test --offline --locked --release --bin nativebuild \
  workspace::tests::measure_checkout_rechecks -- --ignored --exact --nocapture
```

The test creates 1,400 TypeScript files in 70 folders. It runs once without assets and once with 24 files of 1 MiB each. For each tree, compare the median `total_ms` of rounds 2 through 7. Each round measures seven full reads against the approved application digest. Every edit replaces one file with different bytes of the same length and must change the digest.

Inspection reads the files before each timer, so even round 1 has warm inputs. Setup, inspection, edits and cleanup are outside the timer. The [full app check](#fast-development-checks) also exercises the compiler, tests and HTTP output.

### Check one existing test file

For a project-specific regression, inspect the trusted checkout with the release CLI. Review `tasks.test-files` and supply its approval. The task is available on installations that expose the supported Vitest test script. Use the actual path relative to the project root.

```sh
nb=./target/release/nativebuild
project=/absolute/path/to/your/app
"$nb" inspect "$project"
"$nb" test "$project" --file test/cart.test.mjs --workers 2 --approve FILES_DIGEST
```

Repeat `--file` for another file. The approval authorizes file selection on the inspected snapshot. The list is supplied at execution. The CLI preserves the project scope and runs once. It checks every returned test file name, requires at least one passing assertion and reports only the fast check. It never escalates to a full run.

Use a literal `.test` or `.spec` file with a supported JavaScript or TypeScript extension. Avoid aliases and patterns. The CLI rejects ambiguous filters among conventional test filenames before launching Vitest. Custom discovery rules, imports and hooks can still run additional code. Unexpected files in the result invalidate the check. Review the project before approving it. See [measurements on a real application](benchmarks.md#selected-vitest-files).

For frequent edits in a trusted checkout, stop other writers and use the separately approved mode below. This avoids copying installed packages. It can change your source, dependencies and caches, even on failure. Use a project with an eligible Vitest script and no database setup.

```sh
"$nb" test "$project" --file test/cart.test.mjs --in-place --compile-cache --threads --workers 2 --approve -
```

Review the command and source hash in `tasks.test-files-in-place-compile-cache-threads`, then enter that task’s approval digest. You can also pass the digest directly. The three mode flags go together. Do not combine them with `--affected`, `--integration` or `--native-imports` for a file selection.

The [prelaunch scan](design.md#application-builds-and-tests) also checks for matching filenames in generated directories. It refuses symbolic links outside `.git` and `node_modules`. Use the isolated command if the checkout has such links. Custom discovery and hooks may run other code. Both modes require the report to list exactly the requested files and update only `checks.fast`.

Use `--affected` to explore dependencies when the likely test files are unknown. That command may widen to the project suite. Keep full integration and release checks separate.

### Reading a result

For `tools/quick_check.py`, add `--output target/quick-result.json` for a new private JSON report. Choose a new name each time. The check reports its own elapsed time separately from setup. Command timings include each required NativeBuild inspection. Live CPU and RSS samples cover the command trees at 10 ms for the workflow and 100 ms for the app. CPU is per logical core. Shared pages can count more than once. A missed interval and a command with no complete sample are counted separately.

These short runs give one observation per scenario. Use them to reproduce a fault and compare edits during development. Follow the [matched measurement protocol](#application-builds-and-tests) before drawing performance conclusions. Full suites retain their own migrations, integration tests, service restarts, authentication checks and release requirements. The [benchmark history](benchmarks.md#fast-development-checks) keeps these results separate.

## Reference sheet

| Field | Observation |
| --- | --- |
| Source revision and snapshot hash | Unknown |
| Profile, target stage, OS and architecture | Unknown |
| Toolchain versions, worker count and resource limits | Unknown |
| Cache state, database starting state and test outcomes | Unknown |
| Pipeline, job ID and completion state | Unknown |
| Approved worker and permission scope | Unverified |
| Started and ready timestamps in UTC | Unknown |
| First useful result, median, range, p95 and sample count | Unknown |
| Peak memory and swap | Unknown |

Record start and end times for queueing, transfer, execution, export, application startup and readiness. Report wall time from the first start to readiness. Merge overlapping intervals before adding their durations. Identify unexplained gaps above one second.

| Example | Interpretation |
| --- | --- |
| Queue 0–2 s, build 2–12 s, tests 5–9 s, startup 12–15 s | The observed interval is 15 s. Tests overlap the build. Adding all four durations would give 19 s. |
| Build starts at 2 s and has no end timestamp | Leave its duration unknown. |
| Cancelled after 8 s | Record cancellation separately and exclude it from successful runs. |

Keep a target unavailable until a completed run confirms its platform and the project has approved the worker. Both bundled fixtures lack a release pipeline. No worker is configured for them.

## Scheduler baseline

Use the [NB-22 driver](../tests/measure_scheduler.py) with two trusted release binaries built using the same Rust toolchain and dependency lockfile. Save the original binary before rebuilding. Use a fresh private output path for each trial.

```sh
# Run before changing the source.
cargo build --locked --release
trial=$(mktemp -d "$PWD/target/scheduler-XXXXXX")
cp target/release/nativebuild "$trial/baseline"

# Run in the same shell after changing the source.
cargo build --locked --release
python3 -B tests/measure_scheduler.py --baseline "$trial/baseline" \
  --candidate target/release/nativebuild --output "$trial/comparison.json"
cargo test --locked --test scheduler
```

The driver generates two offline Node projects and uses separate temporary state for each binary. It alternates which binary starts each pair. The defaults run 20 fresh processes each for help and inspection, 1,000 short builds and 20 larger builds **per binary**. Increase `--full` for noisy comparisons. Use `--starts 2 --short 3 --full 2` for a smoke test. Each larger build loads 128 modules, evaluates 131,072 functions and publishes a checked result. Inspection for approval happens once outside the timed builds.

External wall time includes process startup through exit. On macOS, the larger builds also use [process-tree sampling](../tests/process_usage.py) every 10 ms. Report the sample count and low, median and peak CPU and resident memory. One logical core equals 100% CPU. Shared pages can be counted more than once. Sampling can miss brief peaks. Other platforms report wall times without these samples.

By default only the candidate receives `NATIVEBUILD_MEASURE_SCHEDULER=1`. Use `--trace-baseline` for two releases that both support these timers. For one-shot runs that return through the CLI, look for a final stderr line starting with `nativebuild.scheduler.v1 ` followed by JSON. The CLI keeps stdout and timeline events unchanged. Help and argument errors can exit inside the parser. Measure those externally. Use the trace for trusted fixtures only, as child code can also write to stderr.

| Field | What the clock includes |
| --- | --- |
| `prepare_ns` | Snapshot, approval, dependency setup, application setup, database startup and image staging |
| `admission_ns` | Lock attempts and cancellation checks, plus static policy resolution, request planning, lease creation, queue schema checks, migration, grant and revalidation when enabled |
| `wait_ns` | Intentional waits for a lock, notification or timed recheck, including wakeup delay |
| `execute_ns` | Task stages, child supervision and validation outside the other measured phases |
| `publish_ns` | Publishing completed artifacts, images and compiler cache updates |
| `cleanup_ns` | Snapshot disposal, process group shutdown, database teardown, image staging removal and artifact rollback. For scheduled v1 workflows this includes the combined terminal write and reservation release. |
| `other_ns` | Remaining main-thread work, including parser and timeline calls outside named phases |
| `total_ns` | Sum of exclusive phase times through the return of the command, before writing the trace and exiting |
| `children` | Direct child launches observed on the main thread, including tool probes |

The [clock](../src/core/trace.rs) attributes nested work to the innermost phase. A late broad test can therefore wait for a slot without counting that wait as test execution. The original `details.queue_ms` covers the initial acquisition including retries, rounded down to whole milliseconds. In static mode it includes the timeline open and grant, plus any later acquisition for a broad fallback. The trace assigns the common timeline open to `other_ns` in both modes. External wall time includes it in full. Use the external clock for startup and shutdown. A trace measures one foreground thread and includes time spent waiting for workers. It cannot count grandchildren, detached services or a second watcher.

The [contention test](../tests/scheduler.rs) holds the heavy lock, checks history, cancels one pending build and permits another to finish. The default CLI creates a snapshot before waiting. A cancelled waiter must leave no snapshot, start no child and publish no output. With static scheduling enabled, pending requests create no snapshot in the first place.

Keep the private JSON, including binary hashes, raw records and error counts. Compare both fixture markers and exported contents. A timeout invalidates the run and preserves earlier samples. A smoke run cannot qualify. Reject changed work or a median regression above 1% on the larger fixture. The numerical verdict applies to this workload only. Check run order, ranges and repeatability before attributing a difference to scheduling. Real applications and simultaneous clients need [separate qualification](intelligent-task-scheduler.md#9-performance-qualification).

## Static scheduler benchmarks

Use the original release binary and trial directory from the [baseline procedure](#scheduler-baseline). The earlier release must support NB-22 timing for both the paired admission and handoff comparisons. Run the following in sequence on an otherwise idle Mac. The generated inputs use Node with SQLite support. The final acceptance test also requires npm access and PostgreSQL 18 tools on `PATH`. Use a new output file for every measurement.

```sh
nb="$PWD/target/release/nativebuild"
python3 -B tests/measure_scheduler.py --baseline "$trial/baseline" --candidate "$nb" \
  --static --trace-baseline --starts 20 --short 1000 --full 160 --output "$trial/isolated.json"
python3 -B tests/measure_queue.py --baseline "$trial/baseline" --binary "$nb" \
  --count 100 --output "$trial/queue.json"
python3 -B tests/measure_handoff.py --baseline "$trial/baseline" --binary "$nb" \
  --pairs 40 --output "$trial/handoff.json"
python3 -B tests/measure_mixed.py --baseline "$trial/baseline" --binary "$nb" \
  --pairs 24 --single --output "$trial/mixed.json"
cargo test --locked --test scheduler --test queue_recovery --test images
python3 -B tests/phase_c.py --static
```

The [queue driver](../tests/measure_queue.py) holds the existing exclusive lock while admitting no heavy work. It checks the pending copy count, samples one and ten waiting clients, reads the 100-request queue, cancels half the requests, edits one source and verifies the remaining builds. The [handoff driver](../tests/measure_handoff.py) measures from unlocking to the next child process start. This is an upper bound on handoff latency and includes preparation in static mode. The [recovery tests](../tests/queue_recovery.rs) kill an owner with and without a surviving worker and require an existing waiter to make progress.

### Concurrent and isolated results

Local macOS measurements from 16 December 2026 used Node 26.12.1. The previous release had the single heavy lock. The static release was tested with one and three heavy slots and one full-check slot. The [mixed workload](../tests/measure_mixed.py) starts two independent Node builds and one SQLite web verification together. The clock starts immediately before the first CLI launch and stops after the last process exits. Each variant completed 48 builds, 24 verifications, 24 writes and 24 route checks across 24 measured batches. The observed peak worker counts were one, one and three respectively.

| Workload and scheduler | Median wall time | Samples | CPU %, low / median / peak | RSS MiB, low / median / peak |
| --- | ---: | ---: | ---: | ---: |
| Mixed, previous | 653.98 ms | 1,676 | 0.0 / 102.5 / 299.8 | 5.7 / 66.6 / 130.6 |
| Mixed, static one | 612.40 ms | 1,582 | 52.8 / 102.4 / 279.5 | 8.5 / 72.8 / 135.9 |
| Mixed, static three | 268.42 ms | 769 | 81.2 / 219.1 / 553.4 | 8.5 / 140.2 / 236.2 |
| Isolated larger build, previous | 252.47 ms | 3,982 | 11.8 / 102.9 / 308.3 | 3.5 / 59.9 / 110.4 |
| Isolated larger build, static one | 253.84 ms | 4,004 | 12.3 / 103.0 / 292.9 | 4.3 / 59.4 / 110.5 |

One core is 100%. The external sampler reads the foreground process tree every 10 ms. Mixed samples include the common Python launcher. Low values can precede worker startup. Sampling can miss peaks or double count shared pages. Inspection for approval happened outside the measured commands. These fixtures measure NativeBuild releases on generated inputs. They establish no speed advantage over npm or a complete application workflow.

With three slots the batch finished 58.96% sooner at the cost of 105.6 MiB more peak RSS. The larger isolated build median changed by +0.54% in 160 pairs. The 95% paired bootstrap interval for that change ran from +0.05% to +1.02% using 5,000 resamples and seed 24. This crosses the 1% limit. Repeat before changing defaults. The 1,000 short pairs took 76.98 ms versus 78.41 ms at the median. Both binaries completed all 1,160 builds with the expected output and zero remaining snapshots.

The `--trace-baseline` option enables the same timers in both releases. The driver subtracts the old admission time from the new one within each pair. A missing build trace invalidates the run. With no intentional wait, the added admission time was 0.828 ms at the median and 0.915 ms at p95 for short builds. On larger builds it was 0.859 ms and 0.966 ms respectively. The limits are 1 ms at the median and 3 ms at p95.

### Queue behavior

At 20 pending requests the previous release held 20 snapshots totaling 5,255,550 bytes. The static queue held zero, including at 100 pending requests. Of those 100 requests, 50 were cancelled, one rejected the changed source and 49 completed. At most three workers ran at once.

| Measurement | Previous | Static | Qualification limit |
| --- | ---: | ---: | ---: |
| Unlock to worker start, p95 over 40 pairs | 40.56 ms | 25.02 ms | 50 ms for admission |
| Read 100 requests, p95 over 20 reads | — | 5.68 ms | 25 ms |
| Cancellation acknowledgement, p95 over 50 requests | — | 8.12 ms | 250 ms |
| Cancellation through waiting CLI exit, p95 | — | 13.33 ms | — |
| Ten waiting clients, aggregate mean CPU | 1.21% | 0.66% | 2% |
| Ten waiting clients, median RSS per process | 4.14 MiB | 4.34 MiB | 5 MiB increase |

The memory comparison uses waiting clients from the previous release as the baseline. The median increase was 208 KiB per process with ten waiters. With one waiter it was 272 KiB. No scheduler helper remains after the clients exit. The [qualification matrix](intelligent-task-scheduler.md#experiment-matrix) also requires sustained use, recovery, fairness and workflow coverage.

## Fair scheduling

Use `trial` from the [baseline procedure](#scheduler-baseline). Keep a copy of the pre-fairness static release for the mixed-version check. The live acceptance test can run without `--previous` on a fresh checkout. The timed comparison requires macOS and Node. Each invocation writes a new private report.

```sh
nb="$PWD/target/release/nativebuild"
cargo test --locked --bin nativebuild core::queue
python3 -B tests/fair_queue.py --binary "$nb" --previous "$trial/baseline"
python3 -B tests/measure_fairness.py --binary "$nb" --pairs 20 --output "$trial/fair.json"
python3 -B tests/measure_queue.py --binary "$nb" --count 100 --output "$trial/burst.json"
```

The [policy tests](../src/core/queue/policy.rs) use a synthetic clock. In the [five-job example](intelligent-task-scheduler.md#ordering-and-fairness) the first full check occupies the only full slot for ten units. Strict FIFO holds two builds behind a second full check. Fair ordering starts those builds at times 2 and 5. The final completion times are 18 and 15 units respectively. A separate test introduces a new competitor on every tick until an old background request wins. The tests also check impossible requests, key conflicts and slot limits.

The [CLI checks](../tests/fair_queue.py) observe ten waiting builds across five projects. Each project must run once before any project runs a second time. Other cases cover staggered arrivals, cancelling a protected request, the previous schema 3 client in both launch orders and an urgent waiting client suspended across two aging intervals. The older request must advance without a new submission.

The [timing driver](../tests/measure_fairness.py) runs the same release with both policies. Each pair uses the same four approved Node builds, two heavy slots and two worktrees. Before timing, an exclusive lock holds the workers until arrivals A1, A2, B1 and B2 appear in that exact order. The clock starts at unlock and ends after the final CLI exits. One warmup per policy precedes the measured pairs. The driver alternates which policy runs first.

Under FIFO, A2 waits for A1 to release the checkout. B1 waits behind A2, then runs alongside it. Under fair scheduling B1 can run alongside A1 and B2 alongside A2. The driver checks these overlaps using actual worker timestamps. It rejects missing or repeated outputs, concurrent writers in a checkout, changed input identities, failed builds and leftover reservations or snapshots.

### Measured queue order

The macOS trial on 16 December 2026 used Node 26.12.1. Each policy completed 80 builds across 20 measured batches. The two checkouts each published two correct outputs per batch. No two writers overlapped within one checkout.

| Policy | Median batch | Range | Batch p95 | Samples | CPU %, low / median / peak | RSS MiB, low / median / peak |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Strict FIFO | 790.0 ms | 758.7 to 828.4 ms | 809.3 ms | 1,737 | 0.0 / 105.7 / 551.0 | 7.6 / 82.0 / 241.9 |
| Fair | 556.9 ms | 523.9 to 595.5 ms | 580.4 ms | 1,278 | 0.0 / 204.3 / 580.4 | 7.7 / 123.0 / 245.0 |

Fair scheduling finished sooner in all 20 pairs. The median fell by 29.5%. Both policies had the same two heavy slots. The gain comes from using the second slot while the other checkout is busy. This workload has a blocked writer by design. A queue of independent jobs may see little change.

The sampler read the foreground process tree every 10 ms, including the shared Python launcher, queue registration and queue reads. The batch clock excludes setup. Low CPU samples can precede worker startup. One logical core is 100%. Summed RSS can double count shared pages and sampling can miss brief peaks.

In a separate 100-request burst, listing the queue took 7.94 ms at p95 across 20 reads. The limit is 25 ms. All 50 cancellations completed, one changed input was rejected, and the other 49 builds published the expected output. Cancellation acknowledgement took 8.18 ms at p95. Ten idle clients used 0.74% of one core on average. No waiting request created a snapshot. These are local fixture results. The [full qualification matrix](intelligent-task-scheduler.md#experiment-matrix) remains open.

## Adaptive scheduling

Build the release binary, then run these checks on an otherwise idle Mac. The optional CPU recovery check needs eight or more logical CPUs. It briefly starts four competing processes. The Phase C check also needs PostgreSQL 18 and npm access.

```sh
nb="$PWD/target/release/nativebuild"
trial=$(mktemp -d "$PWD/target/adaptive-XXXXXX")
python3 -B tests/adaptive_queue.py --binary "$nb" --cpu-recovery
python3 -B tests/phase_c.py --adaptive
python3 -B tests/measure_adaptive.py --binary "$nb" --pairs 20 --output "$trial/mixed.json"
python3 -B tests/measure_adaptive.py --binary "$nb" --pairs 20 --competing-cpu --output "$trial/loaded.json"
```

The [queue checks](../tests/adaptive_queue.py) leave a heavy slot free and independently exhaust the CPU and RAM budgets with small projects. A high host reserve tests cancellation without allocating large amounts of memory. During the recovery check a waiting build must report `cpu_pressure`, then `recovery`, and start before the first build releases its slot. The [suite checks](../tests/phase_c.py) verify seven Vitest tests with one and two workers and reject a third worker above the cap.

Run the two measurement commands again with a fresh trial directory to collect a second set of 20 pairs. The [comparison](../tests/measure_adaptive.py) uses the same release, approvals and worker settings for both strategies. Two generated Node builds and a SQLite verification share two heavy slots. The driver alternates order and excludes a warmup per strategy. It checks worker intervals, output contents, the SQLite route, history and cleanup. The timer spans the first CLI launch through the last CLI exit. It excludes approval inspection and post-run checks.

Each 10 ms foreground sample includes the launcher and its descendants. One logical core equals 100%. Summed RSS can double count shared pages. Samples can miss brief peaks. The optional CPU competitor runs outside the tree. Host pressure and swap readings bracket each batch. These snapshots cannot rule out changes within a batch.

### Measured adaptive admission

This local macOS trial on 16 December 2026 used 10 logical CPUs, 16 GiB of RAM and Node 26.12.1. Both strategies used two heavy slots, one full slot, a 90% CPU target, a 95% RAM budget and a 512 MiB reserve. Only adaptive admission applies the resource budget. Each row covers 40 batches from two trials, 80 correct builds and 40 successful SQLite verifications.

| Additional load | Strategy | Median batch | Range | Batch p95 | Samples | CPU %, low / median / peak | RSS MiB, low / median / peak |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| None | Static | 400.1 ms | 375.5 to 759.5 ms | 549.8 ms | 1,886 | 19.1 / 195.7 / 567.3 | 0.2 / 74.3 / 241.3 |
| None | Adaptive | 398.2 ms | 372.7 to 484.6 ms | 452.2 ms | 1,816 | 34.9 / 195.3 / 518.0 | 6.5 / 72.9 / 241.4 |
| One CPU | Static | 427.9 ms | 414.5 to 499.4 ms | 477.9 ms | 1,949 | 23.5 / 198.5 / 608.5 | 0.2 / 68.7 / 241.5 |
| One CPU | Adaptive | 434.3 ms | 415.1 to 632.5 ms | 502.5 ms | 2,005 | 0.0 / 196.7 / 585.8 | 0.2 / 74.2 / 242.5 |

With no added load, adaptive admission changed the median by -0.48% and peak RSS by +0.03%. It finished first in 21 of 40 pairs. The 95% interval for the median change spans -2.20% to +2.95%.

With a competing process, adaptive admission changed the median by +1.50% and peak RSS by +0.43%. It finished first in 15 of 40 pairs. The 95% interval for the median change spans +0.04% to +3.48%.

The competitor averaged 99.1% of one core in each trial. The intervals use 5,000 resamples of the paired batches with seed 29. They describe variation within each trial.

All 320 host readings showed normal pressure and 3,648.5 MiB of swap in use. All batches reached two concurrent workers. The low RSS readings include the launcher's startup or exit. The two repeated trials retained all outliers. The loaded run showed a small median slowdown and higher p95 with adaptive scheduling.

A separate tuning comparison examined requests whose last wait reason was `telemetry_unavailable`. The prototype used a 50 ms first interval. Its 20 waits took 54 ms at the median, ranging from 52 to 55 ms. With a 20 ms target and a wakeup at the remaining deadline, 40 waits took 21 ms at the median, ranging from 19 to 25 ms. These measurements include admission. The prototype ran earlier, so the timings compare separate sessions.

Keep adaptive mode opt-in. Neither workload met the [promotion rule](intelligent-task-scheduler.md#experiment-matrix) of 10% lower median time or 15% lower peak RSS with at most 1% extra time. The controlled recovery test checks whether admission pauses under real contention. These results do not establish an advantage on production applications.

## Queue controls

Build a release CLI and save the preceding release before rebuilding, as in the [scheduler baseline](#scheduler-baseline). Use a new private trial directory. The [live controls test](../tests/queue_controls.py) needs Node. The two [fallback checks](../tests/phase_c.py) also need npm access or a warm cache and PostgreSQL 18 on `PATH`.

```sh
nb="$PWD/target/release/nativebuild"
python3 -B tests/queue_controls.py --binary "$nb"
python3 -B tests/phase_c.py --static
python3 -B tests/phase_c.py --adaptive
for label in candidate-1 baseline-1 baseline-2 candidate-2; do
  case "$label" in
    baseline-*) binary="$trial/baseline" ;;
    *) binary="$nb" ;;
  esac
  python3 -B tests/measure_queue.py --binary "$binary" --count 100 --output "$trial/$label.json"
done
```

NB-30 exercised pause persistence, reordering, FIFO rejection, queue watch, SQLite writer contention, cancellation and pending diagnostics under load. A three-check no-wait benchmark used one grant. With the heavy lock occupied, a no-wait `fast` request launched zero children and left history unchanged. With capacity available, it ran the empty related selection and one seven-test broad suite. The request ID and admission time stayed the same while new admissions were paused. Both static and adaptive modes passed. One earlier adaptive trial reached the harness timeout during a host memory warning. It passed after pressure cleared with the original policy.

### Local comparison with NB-29

On macOS, the [queue driver](../tests/measure_queue.py) used the same static policy in both releases. The four bursts ran in the order above. Each queued 100 builds with zero pending snapshots, cancelled 50, rejected one stale approval and verified the other 49 outputs with up to three concurrent workers. Both releases met the [latency and CPU limits](intelligent-task-scheduler.md#9-performance-qualification). The newer release had higher p95 latency. These short trials measure queue overhead and cannot establish a full-workflow speedup.

| Pooled client time | NB-29 median | NB-30 median | NB-29 p95 | NB-30 p95 | p95 limit |
| --- | ---: | ---: | ---: | ---: | ---: |
| Read 100 requests, 40 reads per release | 4.74 ms | 4.92 ms | 4.92 ms | 5.66 ms | 25 ms |
| Acknowledge cancellation, 100 per release | 6.70 ms | 7.25 ms | 7.82 ms | 8.65 ms | 250 ms |
| Cancel through waiting CLI exit | 11.02 ms | 12.51 ms | 13.36 ms | 15.37 ms | — |

The following measurements cover ten idle waiting processes together. Each release has 40 samples taken about 100 ms apart. CPU uses one core as 100%. Summed RSS can count shared pages more than once. Sampling can miss short peaks.

| Aggregate usage | Low | Median | Peak |
| --- | ---: | ---: | ---: |
| NB-29 CPU | 0.13% | 0.67% | 3.38% |
| NB-30 CPU | 0.09% | 0.69% | 2.26% |
| NB-29 RSS | 44.75 MiB | 45.09 MiB | 45.34 MiB |
| NB-30 RSS | 44.97 MiB | 45.22 MiB | 45.31 MiB |

The 2% idle CPU budget applies to the mean. NB-30 used 0.72% and 0.90% across its two trials. Median RSS per waiter was 4.52 MiB, up 16 KiB. Host pressure was normal and swap usage was 3,552.5 MiB at all five trial boundaries. No database or VM ran in the timed fixture. Time from release through output verification ranged from 3.59 to 3.63 seconds for NB-29 and 3.60 to 3.72 seconds for NB-30.

## Workflow scheduling

The [functional checks](../tests/workflow_queue.py) use disposable projects and one heavy slot. A child resource held in another project blocks the parent. Pausing after admission still lets verification finish. The driver compares HTTP results with direct execution, injects a failure, stops a running verification and checks cleanup. It requires ten distinct manual executions and only the latest approved input after a burst of 100 same-size watch edits.

On macOS, set `NB30` to the absolute path of a preserved NB-30 release binary. Build the candidate with the same toolchain. The [paired driver](../tests/measure_workflow.py) requires a fresh output path.

```sh
cargo build --locked --release
nb="$PWD/target/release/nativebuild"
trial=$(mktemp -d "$PWD/target/workflow-XXXXXX")
python3 -B tests/workflow_queue.py --binary "$nb"
python3 -B tests/measure_workflow.py --binary "$nb" --baseline "${NB30:?Set NB30 first}" \
  --pairs 240 --output "$trial/workflow.json"
```

The local trial used Apple M5, 16 GiB, macOS 27.2.1 and Node 26.12.1. Both releases ran the same approved SQLite web fixture under static scheduling, with independent state directories. After one warmup each, the driver alternated execution order across 240 pairs. Timing starts before CLI launch and ends after exit. Inspection and approval happen before timing. The first complete `reader POST /books` line marks useful feedback. Each release completed 240 distinct verifications with 720 POSTs and 1,440 route checks, matching direct HTTP results.

| Metric | NB-30 median | NB-31 median | NB-30 p95 | NB-31 p95 |
| --- | ---: | ---: | ---: | ---: |
| Request through cleanup | 119.19 ms | 118.98 ms | 125.91 ms | 126.25 ms |
| First useful feedback | 101.40 ms | 101.21 ms | 107.07 ms | 107.58 ms |
| Queue wait | 1 ms | 1 ms | 1 ms | 1 ms |

The ratio of wall-time medians changed by −0.17%. The median of paired percentage changes was +0.16% (95% bootstrap interval −0.07% to +0.32%, 5,000 resamples). These statistics use different aggregation orders. Both passed the 1% overhead limit, with no clear speed difference. The slowest runs were 148.29 ms and 189.36 ms respectively. The earlier 40-pair prototype trial was inconclusive. Keep any result marked `inconclusive` open, even when the script exits successfully.

Six additional pairs used 10 ms process-tree sampling to keep sampling overhead outside the timed comparison. One logical core equals 100% CPU. Summed resident memory can include shared pages more than once. Sampling can miss short peaks.

| Release | Samples | CPU low / median / peak | RSS low / median / peak |
| --- | ---: | ---: | ---: |
| NB-30 | 70 | 81.6 / 99.8 / 234.1% | 4.78 / 8.71 / 76.86 MiB |
| NB-31 | 66 | 83.2 / 100.1 / 240.0% | 5.12 / 9.48 / 75.83 MiB |

A separate 100-request queue check recorded 5.18 ms p95 reads, 8.71 ms p95 cancellation acknowledgements and 15.41 ms p95 exits. It cancelled 50 requests, rejected one stale approval and verified 49 outputs. These trials cover scheduler overhead. The complete reference workflow and npm comparisons remain open.

## Reference workflow comparison

The [NB-32 pilot](workflow-pilot.md) compares direct Node with three NativeBuild modes on the same two-group SQLite workflow. Run the [functional rehearsal](../tests/workflow_pilot.py) first. The [comparison driver](../tests/measure_pilot.py) gives each route its own temporary home and copy of the fixture.

```sh
trial=$(mktemp -d "$PWD/target/pilot-XXXXXX")
python3 -B tests/measure_pilot.py --binary "$PWD/target/release/nativebuild" \
  --runs 20 --output "$trial/report.json"
```

The local trial on 16 December 2026 used a 16 GiB Apple M5, macOS 27.2.1 and Node 26.12.1. The driver rotated the starting order. Each route shown ran five times with fresh state, once to warm the persistent state, 20 times unchanged and 20 times with a changed value, HTTP assertion and expected output digest. Each run created fresh services and databases. Fresh state includes a new home and any first-use interpreter caches. OS disk caches were uncontrolled.

The clock includes CLI startup, a fresh inspection and approval lookup for every NativeBuild request, queueing, execution, validation by the CLI and synchronous cleanup. Direct Node starts in a prepared checkout. Initial fixture copying, the driver's independent checks and deletion of test directories sit outside the clock. Feedback is the first readiness line after both services respond. All 180 timed requests across the four routes shown completed the same seven stages with two matching test identities, no skips and the expected bytes for each revision.

| Route | Fresh median | Warm median (low–peak) | Warm p95 | Edited median | Warm feedback | Warm queue median |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Direct Node | 113.1 ms | 114.3 (111.2–133.4) ms | 124.1 ms | 114.1 ms | 93.1 ms | None |
| NativeBuild legacy | 121.7 ms | 122.3 (119.3–161.6) ms | 132.6 ms | 124.1 ms | 100.1 ms | 0 ms |
| NativeBuild static | 125.6 ms | 122.8 (121.2–130.2) ms | 128.6 ms | 124.7 ms | 100.3 ms | 1 ms |
| NativeBuild adaptive | 123.7 ms | 124.8 (122.0–134.4) ms | 130.7 ms | 123.7 ms | 102.1 ms | 1 ms |

Direct Node finished first on warm runs. With static scheduling, the supervised child took 112.7 ms and inspection took 3.2 ms at the median. The workload has no npm install, external database process, VM or competing jobs.

The initial static trial spent 2.73 ms in admission at the warm median. A 12-run diagnostic isolated repeated PostgreSQL searches on the host's 37-entry executable path. Restricting that search to integration tasks and workflows with an integration stage lowered the diagnostic median from 2.77 to 0.96 ms. The final paired static admission cost above legacy was 0.93 ms at the warm median and 1.00 ms at p95. Adaptive added 0.98 ms and 1.17 ms respectively. The five fresh trials still added 1.17 ms at the static median and 1.14 ms for adaptive, above the 1 ms target. Keep cold admission and sustained qualification open in NB-33.

The driver sampled six additional runs per route at 10 ms intervals, repeating the final edit with warm state. Sampling covers the run command and its descendants. Inspection is timed separately and excluded from these samples. One logical core equals 100% CPU. RSS can include shared pages twice. Short peaks and startup transitions may be missed. Pressure stayed normal at the recorded boundaries and swap use fell by 8 MiB.

| Route | Samples | CPU low / median / peak | RSS low / median / peak |
| --- | ---: | ---: | ---: |
| Direct Node | 66 | 90.8 / 100.0 / 216.8% | 1.61 / 13.45 / 82.75 MiB |
| NativeBuild legacy | 69 | 85.5 / 100.0 / 226.5% | 4.77 / 11.78 / 86.72 MiB |
| NativeBuild static | 72 | 81.1 / 99.9 / 225.0% | 4.98 / 14.22 / 87.41 MiB |
| NativeBuild adaptive | 76 | 29.0 / 99.8 / 222.2% | 4.98 / 9.92 / 86.25 MiB |

The separate failure rehearsal rejected a known failing edit. Service loss, an incorrect migration and a worker failure each failed the NativeBuild run. Missing tests, extra skips and mismatched bytes produced incomplete results. One stop during live service operation took 361 ms through CLI exit. This is a single active stop, separate from the queued cancellation budget.

## Scheduler qualification

NB-33 uses [fixed limits for each workload](intelligent-task-scheduler.md#9-performance-qualification). Keep the scheduler disabled unless explicitly enabled. Select static when enabling it without a strategy. Review any change to these defaults separately against the [decision record](benchmarks.md#scheduler-qualification-and-rollback).

For a [short diagnostic](benchmarks.md#static-scheduler-admission-on-local-builds), use the isolated command below with `--short 100 --full 40` and a separate output file. This produces a `smoke` verdict. With `--trace-baseline`, `paired_wall_ms` reports candidate minus baseline for each complete, successful pair. The driver subtracts the execution phase from wall time within each pair before summarizing `outside_execution`. This remainder includes process startup, waiting, preparation, publication and cleanup. Use `added_admission_ns` for admission alone. The driver records missed 10 ms resource samples for the larger builds on macOS.

Use an otherwise idle Mac with Node and SQLite support. Supply trusted release binaries via `NB_LEGACY` (pre-queue schema 2) and `NB_EARLY_STATIC` (initial schema 3 without priority or pressure). Preserve those binaries and their hashes before rebuilding. All checks use disposable state. The archived releases only seed old state or provide the old waiter comparison. Use the same current binary on both sides of the isolated comparison.

```sh
cargo build --locked --release
nb="$PWD/target/release/nativebuild"
trial=$(mktemp -d "$PWD/target/qualification-XXXXXX")
python3 -B tests/check_scheduler_upgrade.py --binary "$nb" \
  --legacy "$NB_LEGACY" --early-static "$NB_EARLY_STATIC"
python3 -B tests/workflow_pilot.py --binary "$nb"
python3 -B tests/measure_scheduler.py --baseline "$nb" --candidate "$nb" \
  --static --trace-baseline --starts 20 --short 1000 --full 160 --output "$trial/isolated.json"
python3 -B tests/measure_handoff.py --baseline "$nb" --binary "$nb" \
  --pairs 40 --output "$trial/handoff.json"
python3 -B tests/measure_queue.py --baseline "$NB_LEGACY" --binary "$nb" \
  --count 100 --output "$trial/queue.json"
python3 -B tests/measure_adaptive.py --binary "$nb" --pairs 20 --output "$trial/mixed.json"
python3 -B tests/measure_interactive.py --binary "$nb" --pairs 100 --output "$trial/interactive.json"
python3 -B tests/scheduler_budgets.py --scheduler "$trial/isolated.json" --adaptive "$trial/mixed.json"
```

The [budget check](../tests/scheduler_budgets.py) reconstructs the isolated pairs, rejects failed or missing work and checks the added admission median and p95 on both fixtures. The isolated driver's own verdict only covers the larger build median. Check both the change of medians and the paired median percentage change. Use the upper end of a 95% paired bootstrap interval for the latter (5,000 resamples, seed 31). For mixed batches, compare the overall RSS peaks and the paired changes in per-batch peaks. Exit 0 means the admission, build and mixed gain checks passed. Exit 1 means a limit was exceeded, evidence was inconclusive or neither gain qualified. Exit 2 indicates unusable input. Check handoff, queue, interactive and sustained results separately before any promotion.

The [interactive comparison](../tests/measure_interactive.py) alternates strategies after one warm-up per scenario. The first useful result is the terminal event for a silent Node syntax check. Time from fresh inspection during an active build or from an atomic same-size save in a persistent watch session. Check each generation, input hash, request, outcome and published build. Jitter saves over the polling period. Compare the two p95s separately with a paired bootstrap (2,000 resamples, seed 33). Each upper bound must be at most 1.05 times static. Smaller runs such as `--pairs 2` are smoke checks. Also run `python3 -B tests/workflow_queue.py --binary "$nb"` for superseded generations.

If another scenario fails, retain each incomplete report and run independent checks with new output paths. The isolated check below returns the admission and build verdict with no adaptive result. A single interactive scenario cannot qualify both. Keep rapid saves separate from this sequential comparison.

```sh
python3 -B tests/scheduler_budgets.py --scheduler "$trial/isolated.json" --admission-only
python3 -B tests/measure_interactive.py --binary "$nb" --scenario watch_edit \
  --pairs 100 --output "$trial/watch.json"
python3 -B tests/measure_sustained.py --binary "$nb" --legacy "$NB_LEGACY" \
  --strategy static --seconds 6 --interval 3 --output "$trial/static.json"
```

Exercise [fairness](../tests/fair_queue.py), [controls](../tests/queue_controls.py) and [adaptive limits](../tests/adaptive_queue.py) with `--binary "$nb"`. Add `--previous "$NB_EARLY_STATIC"` to the fairness check. Keep memory pressure protections enabled. For repeated [owner recovery](../tests/queue_recovery.rs), run the three debug tests serially in 34 passes. These cases kill only disposable CLI owners created by the test.

```sh
(
  set -e
  for pass in $(seq 1 34)
  do
    cargo test --locked --test queue_recovery -- --test-threads=1
  done
)
```

### Sustained use and rollback

```sh
python3 -B tests/measure_sustained.py --binary "$nb" --legacy "$NB_LEGACY" \
  --seconds 3 --interval 3 --output "$trial/smoke.json"
python3 -B tests/measure_sustained.py --binary "$nb" --legacy "$NB_LEGACY" \
  --output "$trial/hour.json"
```

The [paced workload](../tests/measure_sustained.py) schedules 121 rounds over at least an hour by default. Each round visits separate clean and upgraded homes for both strategies, reverses their order on alternate rounds and rotates the first project. Two builds and one SQLite verification run per home. Initial approvals, seeding, history checks and pacing are outside each batch clock. The report separates initial, warm, early and late samples. Compare queue waits per project, process-tree RSS, host swap and pressure, completion and return to idle. The queue command performs recovery before the timeline check. A short or interrupted report cannot establish sustained behavior. A completed hour still needs review for growth and starvation.

The report distinguishes completion rate across the paced interval from jobs per minute of active batch time. An interval over 30 s or duration under one hour yields a smoke check. A full-duration run limited to one strategy is partial. Preserve the results when a batch fails and resolve host contention before rerunning. Increasing timeouts or disabling pressure gates changes the comparison.

To roll back, pause the queue with `nativebuild queue pause`, drain active jobs and inspect `nativebuild queue --json` and `nativebuild scheduler status . --json` for pending work and reservations. Resolve any pending requests with their owners before changing policy. Restore the previous policy in the same state directory. Set `scheduler.enabled` to `false` for the original single lock. Preserve the timeline and artifacts. A pause persists across policy changes. Use `nativebuild queue resume` only when ready to accept scheduled work again. The [upgrade rehearsal](../tests/check_scheduler_upgrade.py) checks history, output bytes and lock identity through these changes. The [workflow pilot](workflow-pilot.md) separately repeats direct Node on a disposable checkout after cancellation and drain.

## Direct Node and repeated workflows

Use the [single-run comparison](../tests/measure_speed.py) to measure the cost of running the same workflow through NativeBuild. Save the previous release as `target/previous-nativebuild` before rebuilding. The [repeat comparison](../tests/measure_repeat.py) needs only the new release. Both drivers use private temporary homes, the static scheduler, and unmodified copies of the [reference workflow](workflow-pilot.md).

```sh
nb="$PWD/target/release/nativebuild"
prior="$PWD/target/previous-nativebuild"
trial=$(mktemp -d "$PWD/target/direct-XXXXXX")
python3 -B tests/measure_speed.py --binary "$nb" --baseline "$prior" \
  --runs 24 --output "$trial/default.json"
python3 -B tests/measure_repeat.py --binary "$nb" --count 4 \
  --runs 20 --output "$trial/repeat.json"
```

On Apple silicon, repeat the comparison with the [optional standalone runtime](workflow-pilot.md#try-a-standalone-node-build). The preparation step runs outside the benchmark.

```sh
runtime=$(python3 -B tools/prepare_workflow_node.py)
python3 -B tests/measure_speed.py --binary "$nb" --baseline "$prior" \
  --runtime "$runtime" --runs 40 --output "$trial/speed.json"
python3 -B tests/measure_repeat.py --binary "$nb" --count 4 \
  --runtime "$runtime" --runs 20 --output "$trial/repeat-alt.json"
```

The single-run driver times a fresh inspection and approval lookup through CLI exit. It compares each edited input, expected test list, and output digest across routes. It checks which Node executable NativeBuild selected and rotates command order. With `--runtime`, the previous release still uses the default Node. Read `verdict` for the comparison with direct Node on the same runtime. Read `default_node_verdict` to compare against the original installation.

Each timed batch includes one inspection, one approval lookup, four complete checks and cleanup. The direct baseline sums four separate `node workflow.mjs` process times. The driver validates and removes the direct outputs outside the clock. Each route must produce eight passing test results, start and stop sixteen listeners, and export the expected bytes. This measures repeated launches. A custom Node program that keeps its own host alive would require a separate comparison.

The drivers require at least 20 pairs and a paired 95% bootstrap interval for the median percentage change that excludes zero. The change between route medians must agree in direction. Single checks require agreement on both warm and edited runs. The [NB-21 speed requirement](roadmap.md#nb-21--verify-coverage-and-speed-before-desktop-work) applies separately.

### Results on Apple silicon

On 16 December 2026, the 16 GiB Apple M5 ran both distributions of Node v26.12.1 on macOS 27.2.1. The Homebrew single-run comparison used 24 warm and 24 edited pairs. The standalone comparison used 40 of each. Each batch comparison used 20 warm pairs of four runs. Times cover the entire request in milliseconds.

| Checks | Node build | Route | Warm median | Warm p95 | Edited median | CPU % low / median / peak | RSS MiB low / median / peak |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |
| One | Homebrew | Direct Node | 119.5 | 124.0 | 120.6 | 90.4 / 99.8 / 219.2 | 1.7 / 11.1 / 82.7 |
| One | Homebrew | NativeBuild | 130.9 | 141.7 | 131.4 | 83.6 / 100.5 / 220.5 | 5.0 / 9.9 / 88.5 |
| One | Standalone | Direct Node | 66.6 | 72.6 | 67.4 | 81.3 / 114.8 / 226.4 | 1.3 / 65.2 / 96.8 |
| One | Standalone | NativeBuild | 76.9 | 80.5 | 77.8 | 74.9 / 111.8 / 219.9 | 4.9 / 66.4 / 101.8 |
| Four | Homebrew | Direct Node | 464.7 | 525.3 | n/a | 64.8 / 100.1 / 226.5 | 1.7 / 13.4 / 82.8 |
| Four | Homebrew | NativeBuild | 273.6 | 298.7 | n/a | 80.1 / 112.5 / 229.8 | 5.8 / 93.0 / 103.2 |
| Four | Standalone | Direct Node | 271.3 | 311.4 | n/a | 79.3 / 114.1 / 225.9 | 1.3 / 66.7 / 96.7 |
| Four | Standalone | NativeBuild | 221.3 | 239.7 | n/a | 76.6 / 119.0 / 232.5 | 5.1 / 108.4 / 115.6 |

Sharing startup across four full checks saved 41.1% of the median time with Homebrew and 18.4% with standalone Node. The paired median savings had 95% intervals of 39.9% to 41.7% and 18.0% to 20.0%, respectively. The host retained more memory between attempts. Peak RSS increased by 20.4 MiB and 18.9 MiB, respectively.

Direct Node remained faster for one run on either executable. In the 40-pair trial, changing the distribution brought NativeBuild to 76.9 ms against 114.8 ms for direct Homebrew Node. Direct standalone Node took 66.6 ms in that trial. Switching distributions accounts for the gain. The CLI spent 3.3 ms on inspection and 66.4 ms executing the child at the median. Single-run comparisons with the previous release on Homebrew were inconclusive. Keep the single-workflow speed target open.

Separate resource runs sampled the live process tree every 10 ms, with six single requests or four batches per route. Samples exclude inspection and may miss short peaks. CPU at 100% uses one logical core. RSS can include shared pages twice. The direct baseline repeatedly returns to low memory use during startup. The Node host stays alive between attempts in a batch. Memory pressure was normal at the recorded boundaries. Swap use stayed flat or declined.

## Single verification with two workers

The [current workflow](workflow-pilot.md#review-a-worker-budget) uses `node:http` for all routes. The preceding measurements used `fetch`. Use the same revision of the fixture for each direct comparison. The [speed driver](../tests/measure_speed.py) verifies the source, execution mode, Node identity, service lifecycles, test identities and output hash. Each revision has its own output expectation.

Save the previous release as `target/previous-nativebuild` before rebuilding. Run the following on macOS with Node 26 and the release binaries.

```sh
nb="$PWD/target/release/nativebuild"
prior="$PWD/target/previous-nativebuild"
trial=$(mktemp -d "$PWD/target/workers-XXXXXX")
python3 -B tests/measure_speed.py --binary "$nb" --baseline "$prior" \
  --inline --workers 2 --runs 40 --output "$trial/homebrew.json"
python3 -B tests/measure_speed.py --binary "$nb" --baseline "$prior" \
  --inline --runs 24 --output "$trial/serial.json"
```

For a second distribution on Apple silicon, select the [prepared executable](workflow-pilot.md#try-a-standalone-node-build) for **every** route.

```sh
runtime=$(python3 -B tools/prepare_workflow_node.py)
PATH="$(dirname "$runtime"):$PATH" python3 -B tests/measure_speed.py \
  --binary "$nb" --baseline "$prior" --inline --workers 2 --runs 40 \
  --output "$trial/standalone.json"
```

The driver sends the reviewed fixture's digest over stdin. The clock includes reading the inspection, checking the workflow contract, sending the digest, admission, verification, validation and cleanup. It excludes human reading time. The previous binary runs the same fixture with separate inspection and the default worker budget.

Read `default_node_verdict` for the comparison with `node workflow.mjs`. With `--workers 2`, the primary `verdict` compares NativeBuild with `NATIVEBUILD_WORKERS=2 node workflow.mjs`. Both commands prepare two workers, then run the exports in order. This comparison shows the cost of the CLI when Node does the same scheduling.

### Compare two releases with inline approval

When both releases support inline review and worker budgets, add `--matched-baseline`. This gives both CLIs the same review, digest reply, two-worker limit and scheduler trace. Direct Node with two workers remains the primary comparison. Use the same `nb`, `prior`, `trial` and `runtime` values as above.

```sh
python3 -B tests/measure_speed.py --binary "$nb" --baseline "$prior" \
  --inline --workers 2 --matched-baseline --runs 80 --output "$trial/paired-homebrew.json"
PATH="$(dirname "$runtime"):$PATH" python3 -B tests/measure_speed.py \
  --binary "$nb" --baseline "$prior" --inline --workers 2 --matched-baseline \
  --runs 80 --output "$trial/paired-standalone.json"
```

Use `wall_ms` to decide which command finished first. Read `wall_delta_ms` for the difference within each pair, in candidate minus reference order. A negative value favors NativeBuild. With 20 or more pairs the report includes a 95% bootstrap interval for the median difference.

Use `non_execute_ms` to diagnose the CLI. This is wall time minus the scheduler's execution phase, which covers Node identity checks, child supervision and evidence validation. The remainder includes process startup, inline approval, queue handling, snapshot preparation and final cleanup. It includes `outside_trace_ms`, the time before and after the main-thread trace. Inspection overlaps that trace. Adding inspection to the phase totals would count part of the command twice.

The [benchmark history](benchmarks.md#single-workflow-history) records timings, resource samples and paired differences for these runs. Use [the recording option](benchmarks.md#record-a-comparison) to add a new comparison. Keep the two-worker Node reference even when it finishes first.

### Earlier comparison with the default worker budget

On 16 December 2026, the Apple M5 ran Node v26.12.1 from Homebrew and the standalone distribution. Each comparison rotated four routes through eight fresh, 40 warm and 40 edited trials per route. Times are milliseconds. Six additional warm runs per route supplied 10 ms process-tree samples. These include the inline review for the new CLI. They exclude the separate inspection process for the previous CLI. One logical core equals 100% CPU. RSS can include shared pages twice and short peaks can fall between samples.

| Node build | Route | Warm median | Warm p95 | Edited median | CPU % low / median / peak | RSS MiB low / median / peak |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Homebrew | Direct Node | 109.2 | 123.4 | 110.1 | 90.5 / 100.0 / 125.0 | 1.7 / 9.2 / 62.5 |
| Homebrew | Previous CLI | 118.8 | 129.4 | 120.1 | 75.2 / 99.8 / 121.9 | 4.9 / 9.8 / 67.7 |
| Homebrew | NativeBuild | 105.2 | 110.7 | 106.2 | 82.4 / 99.8 / 227.1 | 5.1 / 8.7 / 74.1 |
| Homebrew | Direct Node, 2 workers | 98.5 | 109.8 | 99.4 | 90.6 / 99.9 / 249.6 | 1.7 / 3.9 / 69.0 |
| Standalone | Direct Node | 61.9 | 69.4 | 62.5 | 80.2 / 106.5 / 146.3 | 1.3 / 62.7 / 76.0 |
| Standalone | Previous CLI | 72.1 | 79.9 | 73.8 | 73.0 / 109.0 / 149.7 | 5.6 / 68.7 / 81.1 |
| Standalone | NativeBuild | 58.3 | 64.9 | 58.7 | 74.8 / 108.3 / 280.3 | 5.4 / 58.9 / 87.7 |
| Standalone | Direct Node, 2 workers | 50.5 | 59.5 | 52.0 | 76.0 / 130.0 / 256.8 | 1.2 / 61.6 / 82.8 |

Compared with ordinary direct Node, the two-worker CLI took 3.6% less time at the warm median on Homebrew and 5.8% less on the standalone build. The paired median savings had 95% intervals of 1.9% to 3.7% and 4.0% to 7.3%, respectively. After edits the median savings were 3.6% and 6.1%. Worker startup overlapped service checks and raised peak CPU use. The first readiness message still arrived later through NativeBuild.

Direct Node with the same two-worker budget finished 6.7 ms and 7.8 ms earlier at the warm median. In a separate 24-pair Homebrew control without early worker preparation, inline approval alone took 123.5 ms against 117.7 ms for direct Node. The comparison with the previous CLI was inconclusive in that control. Keep the two-worker choice explicit. The measurements cover the bundled workflow only. The full application speed requirement remains open.

### Memory across workflow revisions

A separate Homebrew comparison rotated 24 pairs of four complete checks. Each NativeBuild batch used the same `--repeat 4` protocol with one fresh worker per attempt. The earlier revision used `fetch` and the current revision uses `node:http`. Both used the same test files, HTTP assertions, seven stages and expected output. The revision comparison includes both the CLI and the fixture changes. Six more batches per route supplied the resource samples.

| Route | Median ms | p95 ms | CPU % low / median / peak | RSS MiB low / median / peak |
| --- | ---: | ---: | ---: | ---: |
| Direct Node, earlier fixture | 534.3 | 840.7 | 13.8 / 99.7 / 220.8 | 1.0 / 13.9 / 83.4 |
| Previous CLI and fixture | 307.7 | 434.8 | 84.7 / 110.0 / 220.7 | 5.1 / 92.9 / 101.8 |
| Direct Node, current fixture | 482.4 | 567.3 | 53.4 / 99.8 / 126.6 | 1.2 / 5.4 / 63.0 |
| NativeBuild, current fixture | 275.3 | 385.9 | 0.0 / 108.0 / 138.5 | 4.7 / 71.6 / 77.6 |

Memory pressure changed from normal to warning during the batch comparison and returned to normal during a separate 24-pair single-run check. Swap use stayed flat. Treat the long tails as load-sensitive. On that second single-run check with the current fixture, warm medians were 111.4 ms for NativeBuild and 117.1 ms for ordinary direct Node. Edited medians both rounded to 115.0 ms. The interval included zero, so that edited result is inconclusive.

## Offline container inventory

Run the [offline driver](../tests/image_reference.py) on macOS after a release build. It checks both fixtures and a Docker-dependent script with network access and child processes denied. The inventory must report the dependency without exposing the interpolated variable, starting tools or creating state.

```sh
python3 -B tests/image_reference.py --offline-bench
```

On the same Mac, each probe read 10,000 files of 128 bytes each, a Dockerfile and an ignore file. All five runs per probe accounted for 10,002 files. The previous NB-12 `explain` probe took 153.5 ms at the median on the NB-30 binary. The current release produced the following results.

| Offline command | Low | Median | Peak |
| --- | ---: | ---: | ---: |
| `explain` | 146.6 ms | 155.6 ms | 166.8 ms |
| `inspect --containers` | 141.6 ms | 146.6 ms | 182.1 ms |

Both operations stayed within the two-second median budget. They answer different questions. The inventory identified the build and runtime stages for both fixtures and left Docker independence unknown. Live Apple Container and standalone BuildKit checks remain open under [NB-35](containerization.md#nb-35--export-a-verified-oci-image).

## Scheduler policy preview

Run the [policy benchmark](../tests/measure_policy.py) from the project root after a release build.

```sh
trial=$(mktemp -d "$PWD/target/policy-XXXXXX")
python3 -B tests/measure_policy.py --binary target/release/nativebuild --output "$trial/policy.json"
```

The driver alternates 1,000 pairs of fresh processes. One uses defaults and one resolves both policy files. Each checks a threaded request, its priority and worker bounds. The state directory must remain unchanged. The internal `admission_ns` timer covers policy resolution on this command. External wall time also includes CLI startup, output and exit. Apply the 1 ms median and 3 ms p95 limits to internal resolution. Actual lock acquisition remains a separate [NB-22 measurement](#scheduler-baseline).

## Native resource measurements

The independent Python [command](../tests/process_usage.py) and [session](../tests/session_process.py) samplers use one Mach timestamp at the end of each process-tree read. In these samples, `elapsed_ms` is the endpoint relative to the request or command. `interval_ms` is the actual duration behind `cpu_pct`. To recover sampled CPU milliseconds, sum `interval_ms * cpu_pct / 100`. If a session is missing its initial tree, the next usable snapshot establishes the baseline. Its unobserved work stays out of that sum. This [timing correction](benchmarks.md#using-one-clock-for-cpu-samples) applies to the Python benchmarks.

For a trusted command on macOS, set `NATIVEBUILD_MEASURE_RESOURCES=1`. The process starts one sampler thread and joins it before exit. Look for the `nativebuild.resources.v1 ` JSON line on stderr. Other platforms report unsupported counters. No process or service stays behind.

- `samples` contains the last 1,800 readings at 100 ms intervals. `summary` gives low, median, peak and valid counts for the retained readings. `summary_window` identifies the interval. `overall` retains low, peak and counts across the command. `dropped` counts evicted records and `missed` counts skipped deadlines.
- `cpu_pct` includes the CLI, descendants and CPU time transferred to parents as children exit. One logical core equals 100%. `rss_bytes` sums live resident memory. `processes` includes the CLI and `children` counts its direct live children. Threads inside a process share its entry. A detached service or VM can consume resources outside this tree.
- `host_cpu_pct` counts the whole machine on a 0 to 100 scale. `pressure` can be normal, warning or critical. `swap_bytes` is host swap in use. `swap_delta_bytes` is the signed change since the preceding reading. The initial counter read establishes the baseline.
- Missing readings are null. Counter resets and stale intervals suppress rates. A short command can finish before the first sample. Look at valid counts before interpreting the summary. Shared pages can be counted more than once, and brief peaks can fall between samples.

Run the [independent cross-check](../tests/measure_resources.py) on macOS with a release binary. The generated Node parent and child each hash 2 GiB using a reusable 32 MiB buffer. Each run must produce both expected digests and leave no workers or snapshots behind.

```sh
trial=$(mktemp -d "$PWD/target/resources-XXXXXX")
python3 -B tests/measure_resources.py --binary target/release/nativebuild --pairs 60 \
  --output "$trial/resources.json"
```

The driver alternates sampling off and on and measures both groups with [the external sampler](../tests/process_usage.py). It compares 100 ms endpoints on the shared Mach clock. Up to one final interval may differ when the CLI exits. Record unmatched endpoints, skew, CPU differences in percentage points, RSS differences in bytes and process-count differences. A process can exit between two close samples. Report the largest disagreement as well as the median. A verdict within the 1% median wall-time budget only qualifies overhead. Review sampling error before using resource signals to schedule work.

### macOS scheduler measurements

On 16 December 2026 a release build ran both generated fixtures on a ten-core ARM64 Mac with Node 26.12.1. Across 1,000 policy pairs, internal resolution took 0.057 ms at the median and 0.085 ms at p95 with defaults. With both files present it took 0.109 ms and 0.169 ms respectively. Median process time including startup was 2.65 ms and 2.69 ms.

Across 60 hashing pairs, median wall time was 827.31 ms with native sampling off and 826.75 ms with it on. The 0.07% difference fell within the overhead budget. All 120 commands produced both expected digests and left no workers or snapshots behind. The table shows low, median and peak values across live readings.

| Reader | Native sampling | Samples | Process-tree CPU % | RSS MiB |
| --- | --- | ---: | ---: | ---: |
| External | Off | 481 | 68.84 / 196.90 / 216.41 | 8.59 / 155.39 / 156.66 |
| External | On | 484 | 38.00 / 196.89 / 211.19 | 70.23 / 155.52 / 156.73 |
| Native | On | 483 | 36.90 / 197.30 / 212.26 | 70.36 / 155.50 / 157.41 |

The readers matched 483 intervals with a median endpoint difference of 6.63 ms and a maximum of 9.13 ms. One extra external reading fell at command exit. Absolute CPU differences had a median of 4.17 percentage points and a maximum of 18.29. The median RSS difference was zero and p95 was 32 KiB. The largest difference was 80.30 MiB when one reader saw three processes and the other saw two. Treat individual readings near worker exit with caution. This fixture measures monitoring overhead only. These measurements used the default single heavy slot.

With both diagnostics off, the larger NB-22 build fixture took 1.94% longer at the median across 60 pairs. A second trial reversed the starting order and found a 0.46% increase across 160 pairs. Pooled medians were 275.51 ms on NB-22 and 277.05 ms on the new build, a 0.56% increase. Resampling whole pairs 5,000 times gave approximate 95% intervals of −0.27% to +1.36% for the build comparison and −0.72% to +1.38% for monitoring overhead. Both intervals extend above the 1% limit. These runs leave release qualification open.

## Local development sample

On 15 December 2026 a macOS ARM64 release build ran the two synthetic fixtures with Node 26.12.1 and TypeScript 5.9.3. Neither workload starts a database. The sample compares direct `tsc --noEmit` with `nativebuild run` from process start to exit. The CLI includes snapshot creation, verification, SQLite events, task execution and cleanup. Inspection happens before timing. Each pair alternated order for 20 measured runs after warmup. All measured checks passed.

| Workload | Direct median and range | CLI median and range | Added median time |
| --- | ---: | ---: | ---: |
| [SQLite web fixture](../fixtures/sqlite-web/package.json) | 167 ms (161–179) | 211 ms (204–223) | 44 ms |
| [PostgreSQL suite fixture](../fixtures/postgres-suite/package.json) | 168 ms (161–181) | 214 ms (200–227) | 46 ms |

Both small fixtures met the proposed 250 ms overhead budget. The measurements do not establish application-scale performance or isolate the cost of each step. A separate failing assertion and an invalid type assignment in each disposable fixture made the run and benchmark fail as expected.

An isolation check used a fresh compiler cache for each fixture, then repeated the same incremental check. Both cold and warm runs passed for both profiles. The original source files and sentinel SQLite databases remained byte-identical. An existing preview continued to serve the same page, hashed script and image.

The packaging comparison used a one-file scratch context, a new destination each time and 20 measured runs per binary per size. Each run produced the same digest as the baseline for its size.

| Input | Original release median and range | Current release median and range |
| --- | ---: | ---: |
| 1 KiB | 2.58 ms (2.33–2.91) | 2.74 ms (2.47–3.33) |
| 16 MiB | 35.95 ms (34.90–37.16) | 35.75 ms (35.14–36.98) |

The distributions overlap. Neither median exceeded the proposed 10% regression threshold. Run `python3 check.py` for the separate built-in packaging checks. Follow the [full benchmark protocol](design.md#measuring-an-improvement) for optimization decisions.

## Next.js type checks

On macOS, use a **trusted disposable copy** outside any Git working tree. Include the application sources and tests, its installed npm dependencies, package manifests, lockfile, TypeScript configuration and Next.js configuration. Start without `.next` or build-info files. The [driver](../tests/measure_next.py) expects a `src` directory, a project that includes `src/*.ts`, and npm’s type check to write `tsconfig.tsbuildinfo`. It approves and executes both commands automatically. It creates a temporary probe inside the copy and leaves npm’s generated outputs there.

```sh
cargo build --release --locked
npm ci --prefix tools/typescript --ignore-scripts --no-audit --no-fund
python3 tests/test_process_usage.py
python3 tests/measure_next.py --disposable /absolute/path/to/scratch/app \
  --runs 5 --output target/next-check.json
```

The driver runs one cold pair with fresh compiler state, then alternates command order for five unchanged pairs and five edits. File size and modification time stay constant after the first edit. A final pair must report TS2322 in the probe, followed by a passing fix. The driver compares local input names from compiler build info after each successful pair. Compiler libraries and dependency files can differ. The cold case includes installed dependencies and may benefit from the operating system’s file cache.

Compare both command wall time and the total with fresh inspection. The total is the median of per-run sums. It excludes human review time. Command time includes snapshot creation and cleanup. The [sampler](../tests/process_usage.py) records the foreground process tree every 100 ms during execution. CPU is interval work with 100% per logical core. Resident memory sums simultaneous process RSS and can count shared pages twice. Low, median and peak pool the observed samples for each case. Startup and cleanup can lower the median, and short peaks can fall between samples. These measurements describe the whole workflow with two different compilers.

## Application builds and tests

Use [the application comparison driver](../tests/measure_app.py) on macOS with separate **trusted disposable copies** outside Git, including installed npm dependencies. Start each comparison without `.next` or environment files. The driver approves and runs project code, leaves npm output in the disposable directory and deletes its temporary NativeBuild state. Supply `--profile PATH` to apply the same macOS sandbox profile to both commands.

```sh
cargo build --release --locked
python3 tests/measure_app.py --disposable "$build_copy" --task build --runs 3 --output /tmp/build-results.json
python3 tests/measure_app.py --disposable "$test_copy" --task test --workers 4 --runs 3 --output /tmp/test-results.json
python3 tests/measure_app.py --disposable "$thread_copy" --task test-threads --workers 4 --runs 3 --output /tmp/thread-results.json
python3 tests/measure_app.py --disposable "$verify_copy" --task verify --workers 4 --runs 3 --output /tmp/verify-results.json
python3 tests/measure_app.py --disposable "$verify_thread_copy" --task verify-threads --workers 4 --runs 3 --output /tmp/verify-thread-results.json
python3 tests/measure_app.py --disposable "$reuse_copy" --task build-reuse --runs 6 --output /tmp/reuse-results.json
python3 tests/measure_app.py --disposable "$edit_copy" --task build --edit-asset --runs 6 --output /tmp/edit-results.json
python3 tests/measure_app.py --disposable "$route_copy" --task build --edit-route --runs 6 --output /tmp/route-results.json
trial=$(mktemp -d "$PWD/target/application-XXXXXX")
python3 tests/measure_app.py --disposable "$release_copy" --task build --edit-route --runs 7 \
  --baseline "$previous_cli" --binary target/release/nativebuild --record homebrew --output "$trial/results.json"
```

Choose one edit mode per comparison. Use the first pair to populate compiler caches. The driver changes the input before each pair and rejects unchanged approvals, reused outputs and stale results. It removes its temporary inputs on exit.

- `--edit-asset` writes a temporary file in an existing `public` directory and checks its SHA-256 digest in each output.
- `--edit-route` adds a temporary static GET route under `app` or `src/app`. It changes an imported TypeScript value without changing the file size and checks the exported response body in both standalone builds. Use a Next.js App Router project that supports `force-static` and emits a `.body` file for the route. The extra route changes the workload, so compare timings within the same mode.

If npm changes an approved input during a pair, discard that comparison. Check for changes to `tsconfig.json` or newly created directories outside `.next`. Even an empty top-level `cache/` directory changes the approval. Reproduce the expected starting layout in a fresh disposable copy before rerunning both commands.

For `--task build`, supply a trusted earlier CLI with `--baseline` to run npm and both releases on each edit. Each CLI has its own state and compiler cache. Both must approve the same source, agree on cache restoration and report one fresh build per round. Each must support the scheduler trace. The driver checks the published routes and public files against npm and verifies the edit in all three outputs.

For `--task build-reuse`, a comparison with `--baseline` requires edits. The two releases can describe different reuse policies and have separate approvals. The driver validates each approval against its own release, requires the same source hash on both sides and rejects a hit on any edit. These comparisons do not support automatic recording. Add them to the [benchmark history](benchmarks.md) with the policy difference stated explicitly.

Report the first round separately. Six subsequent rounds cover all six execution orders. In the JSON, group `runs` by `pair` and `runner`. Use `total_ms` for elapsed time including inspection, `phases_ms` to locate time inside each CLI and both `inspect_samples` and `samples` for process-tree resources. The overall `summary` includes the first round.

Use `--record homebrew` or `--record standalone` to append the results to the [application build history](benchmarks.md#application-build-history). The label describes the Node distribution on `PATH`. Recording requires two distinct binaries, a new output file, `--edit-route` and one initial round plus full sets of six edits. The driver checks the release digests again after the last round. It writes the private JSON before adding a summary. Both releases must start with empty compiler caches and restore them on every edit. Omit `--record` for a local trial or a project with different cache behavior.

For `--task build-reuse` with `--baseline` and `--edit-route`, the two releases can require different approvals when only one supports a protected SWC package. Keep the inspected source identical and approve each task separately. Require a fresh, matching response on every edit. A true `swc_restored` indicates a compiler restore. Only `reused` indicates an artifact hit. Keep hits out of compilation timings. Include `--probe-http` to record these misses with `--record homebrew` or `--record standalone`.

NativeBuild rows also report preparation, dependency setup, stage durations and compiler cache restoration when available. Subtract the build stage from `total_ms` to estimate time spent on inspection, workspace preparation, dependency setup, publication and cleanup. The timeline ends before snapshot removal. Subtracting `prepare_ms` and `timeline_ms` from `wall_ms` gives a rough estimate of startup and cleanup together. Use the full process time for comparisons.

Use a fresh disposable copy per command. With `test-threads` or `verify-threads` both runners use isolated Vitest threads and a new Node compile cache per invocation. Compare those rows with the project defaults to distinguish a worker configuration improvement from a runner improvement. Keep V8 coverage measurements separate.

Before a cold verification pair, remove any generated outputs in the disposable source or create a new copy. Both verification drivers reject pre-existing project `*.tsbuildinfo` files outside dependency directories. Both also check the default Vite and Vitest cache paths in the source root and installation. The isolated test and verification driver makes a separate CLI input copy before timing starts. Each runner receives the same edits and keeps its own caches. [Vitest’s file-system module cache](https://vitest.dev/config/fsmodulecache.html) can survive between processes in the installation. Record any custom cache path outside the installation and give each runner its own empty directory. Track the first run separately from warm and edited pairs. To interpret peak memory, locate the largest RSS sample within the measured execution phases. A 100 ms sample can span a phase boundary. Use the same interval for both runners.

Check the project's own workflow for required steps outside generated verification. For a separate Knip job, compare `npm run knip` with `nativebuild run "$project" knip --approve "$knip_approval"` on the same input. Include the extra inspection, staging and cleanup in the end-to-end total. Require a passing `checks.knip` and compare the reported findings on a known failure. Check whether configuration depends on Git metadata or files excluded from the snapshot. Record any other project-owned stages and the services they use.

Verification comparisons require a generated application task with `application: true` and `database: false` in the inspection result. The driver runs the project's npm scripts for lint, type checking, tests and build in sequence. It adds the four process times and compares them with one NativeBuild verification including inspection. Each pair must agree on test identities, outcomes, route maps and public file hashes. Use a separate comparison with a new database for each runner when verification requires migrations.

Use `--baseline "$previous_cli" --edit-route --runs 7` with `--task verify` or `--task verify-threads` to compare three runners. Each release needs the same approval, five supervised children, fresh run IDs, matching sources and the same cache state. The driver checks the local Node, npm and package entry points. Use an unused private JSON path outside the application. The `periods` field separates the first round from warm or edited pairs. Paired confidence intervals require at least 20 repeats.

For the opt-in checkout comparison, start with a trusted, disposable source copy on a volume that supports copy-on-write cloning. The [in-place driver](../tests/measure_in_place.py) creates separate checkouts. It alternates order and checks the scope, workers, stage completion, test identities, source and exported responses. Use the same Node compile cache setting for both runners, then omit `--npm-compile-cache` to measure stock npm separately.

```sh
python3 tests/measure_in_place.py --verify --workers 2 --runs 25 --npm-compile-cache \
  --binary target/release/nativebuild --disposable "$trusted_copy" --output "$trial/verify-edited.json"
python3 tests/measure_in_place.py --verify --workers 2 --runs 25 --npm-compile-cache --warm \
  --binary target/release/nativebuild --disposable "$trusted_copy" --output "$trial/verify-warm.json"
```

Add `--include-node` to a trusted build or verification command to compare npm, direct Node and NativeBuild in three independent checkouts. For example, omit `--verify --workers 2` from the first command and use a new output file for a build-only comparison. Use one initial run and complete sets of six rounds so every runner order is represented. The direct reference runs the installed Next.js executable for a build or all five commands individually for verification. It honors the supported heap setting, unit selection, strict lint flag and build mode. The npm and direct references use the project's `tsc --noEmit` settings. NativeBuild specifies its own incremental state. Keep `--npm-compile-cache` to give both references the same Node compile-cache setting as NativeBuild. Omit it to measure stock reference commands. The private JSON keeps paired npm differences under `comparisons` and direct Node differences under `node_comparisons`.

To separate runner order from edit order, add `--order-seed` with a nonnegative integer. Use the same Python version and seed to replay a schedule. The [shuffled comparison](benchmarks.md#checking-previous-builds-and-shuffling-runner-order) used Python 3.9.6 and seed 70.

```sh
python3 -B tests/measure_in_place.py --verify --workers 2 --runs 25 --npm-compile-cache \
  --binary target/release/nativebuild --disposable "$trusted_copy" \
  --include-node --probe-http --order-seed 70 --output "$trial/verify-shuffled.json"
```

The first input and runner order stay fixed. The driver shuffles the edit numbers once, then uses a separate random stream to shuffle each block of six runner orders. Each runner receives the same edit in each round. The JSON keeps `pair` as the chronological round starting at 1. In seeded reports, `edit` identifies the input starting at 0. The recorder regenerates the schedule from `order_seed` and checks each runner, edit and response digest. This option requires edited inputs, `--include-node` and `--probe-http`. Omitting the seed preserves the original schedule. For a shorter development check, use `--runs 7` with a new output file. That covers each order once. Use at least 25 rounds for p95 and paired intervals.

To record a [three-way trusted comparison](benchmarks.md#trusted-checkout-history), use `--include-node --probe-http` and the matching `--record` value. See the [complete recording examples](benchmarks.md#record-a-comparison).

The recorded table shows the median for each runner when it ran first, second or third. Each position occurs twice per six repeats. A consistent gap across positions can indicate that execution order affects timing. Compare the paired results before drawing conclusions. A win means NativeBuild took less total time on the same input. A tie uses exact times before rounding. Both counts exclude the initial build and use all repeats as the denominator.

For an optional live check on macOS, add `--probe-http` to the in-place driver or to `measure_app.py --edit-route`. This executes the trusted standalone server on a temporary loopback port using a separate copy of the export. Confirm that the runtime can serve the generated GET route without rewrites or extra services. The driver requires the launched process to own that listener, an HTTP 200 response and the exact edited body. Probing runs outside all build clocks, inherits the selected sandbox profile and adds no credit for a cached build. Check `http_verified` on every row.

Check negative controls outside the speed comparison. Compare `empty_files_sha256` for files without assertions and `nonpassing_files_sha256` for all failed or skipped files, including teardown failures. The npm report reader requires a passing result by default. For a known nonzero Vitest process, use `vitest(..., success=False)` to compare the exact assertion and empty-file digests. For an all-skipped reference, `allow_empty=True` admits the diagnostic counts. Check the original exit and require NativeBuild to withhold publication on failure. Confirm that the following stages are pending. Keep local verification timings separate from projects that also need services, restarts or live tests.

If test titles contain UUIDv4 tokens, the reports include `uuid_v4_titles` and a diagnostic digest that ignores only those tokens. A matching diagnostic digest can explain generated titles. The exact test comparison still fails, even when counts agree.

For isolated compiler reuse, pass `--task build-reuse-compiler --baseline "$previous" --edit-route --probe-http --runs 7`. The current release runs the separately approved compiler mode. The earlier release uses an ordinary isolated build. Both must execute a compiler, publish a fresh artifact and serve every new response. Record whether the compiler package was restored independently from the Next.js build cache. The first compilation starts with a new private state directory. Use `--record homebrew` or `--record standalone` with the matching Node distribution.

With `build-reuse`, npm runs the build on every pair. The summary groups actual NativeBuild compilations under `nativebuild` and validated hits under `nativebuild-reuse`. Check the group counts and compare hits only as a measure of time to retrieve unchanged output. Report the first compilation cost, including hashing, alongside the hit time. Use `--task build` for repeated compilation comparisons.

If Next.js rewrites `tsconfig.json` during the first npm build, the previous approval expires. Review the generated configuration, prepare a fresh disposable copy with that configuration and rerun. The first pair runs npm first. Later pairs alternate order and allow each tool to keep its own caches. Review the first pair separately from warm runs. Keep CPU load and worker limits comparable, and repeat on the same edit before drawing conclusions. A successful build comparison requires matching app route maps and public file hashes, a server entry point and nonempty static output. Boot each artifact separately to verify runtime behavior. Test comparisons check the selected command, assertion totals and the digest of file, test name and outcome. Generated titles containing random identifiers can change this digest across identical runs. Compare two direct runs to diagnose unstable names. Keep the strict comparison in place until the difference is understood. Database and service checks require separate comparisons on independently provisioned data.

Record command time, inspection time and combined time. For each, the driver samples process-tree CPU and resident memory every 100 ms and reports low, median and peak for execution and for the combined run. One logical core equals 100% CPU. Shared pages may appear more than once and short peaks may fall between samples. Include the cost of isolation and publication. A quicker affected result alone provides no evidence of a faster complete suite.

#### Complete project workflows

Run the project's own full command in independent disposable copies before substituting any stage. Pin the installation, command, test selection, worker counts, migration history, service lifecycle, restart behavior and readiness checks. Include approval inspection, service startup and teardown in both totals. Report which commands NativeBuild owned. Identify services that use Docker. Host process-tree samples omit the Docker VM. Report per-service low, median and peak Docker CPU and memory separately when available. They do not measure total VM cost.

Keep exact file, title and status digests for every group, including duplicates. Compare failing or skipped files even if assertions pass, and preserve the original exit for a failing command. Record all skipped, todo, empty, missing and failed groups. A supplementary local demo or a build after an incomplete verification does not complete the original gate. Require a clean teardown before using another pair. Never create release markers or deploy from a measurement.

### Compare in-place builds with npm

Use the [in-place driver](../tests/measure_in_place.py) on macOS with an APFS volume that supports `cp -cR`. Set `copy` to a trusted disposable standalone Next.js app outside Git, with locked dependencies already installed. Use a real `app` or `src/app` directory, a free `nb-measure-in-place` route, an npm link to the installed Next binary and a stable TypeScript configuration. Start without `.next` or environment files. The driver approves and executes the project code.

```sh
cargo build --release --locked
trial=$(mktemp -d)
python3 -B tests/measure_in_place.py --binary target/release/nativebuild \
  --disposable "$copy" --runs 25 --output "$trial/stock.json"
python3 -B tests/measure_in_place.py --binary target/release/nativebuild \
  --disposable "$copy" --runs 25 --npm-compile-cache --output "$trial/matched.json"
```

Each invocation creates independent clones for npm and NativeBuild and removes them after the trial. The first pair starts without build caches. Every subsequent pair changes a TypeScript import in a static GET route and alternates execution order. Both use the same Node executable. The second trial sets `NODE_COMPILE_CACHE` for npm and its build to the equivalent path in its own clone.

Compare `comparisons.total_delta_ms` and `total_change_pct` across edits only. Each total includes fresh NativeBuild inspection and the entire run through publication and cleanup. npm runs its build script via npm's CLI. The driver separately checks the source hashes, current response, route manifest and public files. It rejects cached NativeBuild results and changed approvals. Process-tree samples use 100 ms intervals. Keep the JSON private and add aggregate results to the [benchmark history](benchmarks.md#in-place-nextjs-builds).

## SQLite web profile

Run `cargo build --release --locked` and then `python3 tests/measure_sqlite.py` from the project root with the pinned Node version. The [comparison script](../tests/measure_sqlite.py) alternates the order of the CLI and direct Node command. Both run the same adapter against disposable project copies. Timing includes copying, process startup, server and database setup, requests and cleanup. The CLI also validates approval and records timeline events. Inspection happens before the clock starts.

A local ARM64 macOS sample with Node 26.12.1 used two warmups and 20 measured runs per side on 15 December 2026.

| Task | Direct median and range | CLI median and range | Median overhead |
| --- | ---: | ---: | ---: |
| Journey | 107.32 ms (104.90–114.07) | 110.37 ms (108.44–122.33) | 3.05 ms |
| Full profile | 108.01 ms (105.33–119.39) | 112.24 ms (109.37–120.58) | 4.23 ms (3.9%) |

The HTTP sequence and SQLite outcome matched on every run. Each journey sent three POSTs and left one published book. Full verification added six serial GETs. The sample met the proposed 500 ms journey overhead and 5% full verification overhead limits. The ranges overlap. These results apply to the bundled fixture on this machine. Both routes use the same test definitions, so the comparison checks runner overhead and consistency. Independent negative cases live in [the SQLite integration tests](../tests/sqlite.rs).

### Incremental feedback with a live preview

A separate run alternated ten erroneous edits and ten fixes to the bundled web fixture after two warmup edits. The median from writing the file through inspection, approval lookup and completion of the incremental TypeScript check was **209 ms** (206–214 ms). TypeScript 5.9.3 reported the expected type error on all ten broken edits. All ten fixes passed. The original preview remained available while the new snapshot passed full verification. The timer used scripted edits. File watching and production bundle compilation were outside this test.

### Automatic saves and production builds

Run `cargo build --release --locked` and `python3 tests/measure_phase_b.py` with the [required tools](../README.md#watch-a-source-file) on your `PATH` and access to the public npm registry. The [acceptance test](../tests/measure_phase_b.py) uses a temporary fixture copy and deletes its caches and exported files when finished. The local sample used macOS ARM64, Node 26.12.1, npm 11.20.0, TypeScript 5.9.3 and esbuild 0.28.2 on 15 December 2026.

| Operation | Samples | Median | p95 | Range |
| --- | ---: | ---: | ---: | ---: |
| Atomic save to watched type check result | 20 | 444.3 ms | 451.2 ms | 410.7–452.7 ms |
| Cold build with npm install | 5 | 775.8 ms | — | 749.5–1,008.0 ms |
| Warm build with a private copy of installed packages | 20 | 329.9 ms | 360.9 ms | 309.9–374.0 ms |

After two warmup saves, the watcher caught ten type errors and accepted ten fixes. The timer includes automatic detection, grouping nearby saves, taking a new snapshot and waiting for the terminal event. The median met the five-second target. The last repaired snapshot passed full verification.

Each of five batches began with a fresh state directory and a network install, followed by four builds of identical source using that installation. Timing ran from CLI launch to exit, including artifact export. Inspection and the separate preview probe were outside the timer. The build always ran esbuild and fetched the production HTML, script and cover over loopback. All 25 output trees matched byte for byte. The original preview still served its starting assets after each build.

A separate edit to the browser script changed the bundle URL and reused the installation. Adding whitespace to the lockfile triggered a new install. The next unchanged build hit the cache. Neither `dist` nor `node_modules` appeared in the source copy. These timings depend on registry latency and the size of this fixture. The sample reports p95 only for groups of at least 20.

A repeat from a clean project copy measured medians of 424.8 ms per save, 781.1 ms per cold build and 317.2 ms per warm build. In a separate concurrency check, two builds started with the same empty cache and one live preview. One installed the packages and the other reused them. The preview responded during both builds and their separate output directories matched. A third build was cancelled and left no artifact.

## Vitest and PostgreSQL

The local Phase C sample used a 16 GB Apple Silicon Mac with APFS on 15 December 2026. Tools were Node 26.12.1, npm 11.20.0, Vitest 4.1.12, TypeScript 5.9.3, node-postgres 8.23.1 and PostgreSQL 18.7. These are synthetic projects. No external database, CI worker or deployment was involved.

Build with `cargo build --release --locked` and follow the [PostgreSQL setup](../README.md#run-a-disposable-postgresql-check). Use a trusted checkout with the public npm registry accessible and no database environment variables.

```sh
cargo test --release --locked -- --include-ignored
python3 tests/phase_c.py
python3 tests/measure_watch.py
python3 tests/measure_vitest.py
python3 tests/measure_postgres.py
```

The [acceptance checks](../tests/phase_c.py) reject a cold fast run before npm starts, test an empty related selection and reproduce the computed-import gap. They seed an unrelated failing test and a route type mismatch. The full command catches both. They reject a missing or empty report, a foreign database connection and a broken migration. A clean integration retry passes. During a live transaction, a narrow check finishes while the next full run waits. Cancelling the queued run and transaction leaves no owned cluster.

### Feedback from two watchers

The [watch measurement](../tests/measure_watch.py) first triggers a failing save during a build of the other fixture. The build fixture includes a three-second delay for this overlap check only. An unrelated edit must preserve the failure. The script then supersedes an active check, repairs the source and edits and deletes a tracked module in quick succession. It alternates 20 web saves and 20 suite saves with both watchers active and warm dependencies.

| Operation | Median | p95 | Range |
| --- | ---: | ---: | ---: |
| Web save to syntax result | 210.2 ms | 280.2 ms | 129.7–285.7 ms |
| Suite save to first direct result | 794.2 ms | 864.8 ms | 693.5–897.9 ms |
| Related tests alone | 268.0 ms | 279.0 ms | 266.0–281.0 ms |
| Suite save to final fast result | 1,064.9 ms | 1,133.3 ms | 963.2–1,180.9 ms |

The direct timer ends when the CLI reports the first passing test. The final timer ends at the terminal JSON event. Both save-to-feedback medians were below their respective five- and ten-second targets.

A separate two-save regression run stopped the active Vitest run by ID and then confirmed that the web watcher still accepted a save. Static packaging also passed all four positive and ten negative checks. An interleaved comparison against the Phase B release binary used three warmups and 20 measured pairs per size. The median changed from 2.48 to 2.49 ms for 1 KiB and from 36.41 to 36.36 ms for 16 MiB. All paired manifest digests matched.

### Full suite

The [comparison](../tests/measure_vitest.py) ran the same `node full.mjs` command directly and through the CLI. For each worker count, both sides ran once to warm up, then alternated order over 20 measured pairs. Each sample includes a fresh project copy, private installed packages, command execution and cleanup. The direct side uses macOS `cp -cR`. NativeBuild validates the installed tree and uses a copy-on-write clone where supported. Installation and inspection are outside the timer. Results include setup overhead particular to each runner.

| Workers | Direct median / p95 | CLI median / p95 | Median difference | System swap start / end |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 1,739.3 / 1,829.1 ms | 1,695.8 / 1,988.8 ms | −2.50% | 4,538 / 4,530 MB |
| 2 | 1,454.2 / 1,540.5 ms | 1,382.6 / 1,489.0 ms | −4.93% | 4,530 / 4,530 MB |
| 4 | 1,252.1 / 1,308.9 ms | 1,192.6 / 1,284.7 ms | −4.75% | 4,530 / 4,410 MB |

All 120 measured commands completed route generation, type checking, lint, dependency validation and seven passing tests. Each median met the 5% overhead budget. The one-worker CLI p95 exceeded the direct p95. System swap includes other applications. Differences in copy and cleanup methods affect the comparison. None of these median differences reached the 20% threshold for claiming a faster full route.

### Disposable database

The [database comparison](../tests/measure_postgres.py) alternated 20 pairs after one warmup per side. Every measured run used a fresh source copy, warm installed packages, a new empty PostgreSQL cluster and the same migration and integration script. The direct runner used the same initialization flags, socket checks and shutdown signal as the CLI. Timing includes cleanup.

| Runner | Median | p95 |
| --- | ---: | ---: |
| Direct | 698.5 ms | 763.1 ms |
| NativeBuild | 639.3 ms | 660.9 ms |

The CLI median was 8.5% lower in this sample. Its median stages were 392 ms for initialization and startup, 6 ms for connection and identity checks, 1 ms for migration, 1 ms for both assertions and 34 ms for shutdown. Total time also includes copying files, launching processes, report validation and cleanup. The individual medians need not add up to the total median. A separate run during other build activity had a CLI p95 of 1,008.1 ms. The scheduler cannot control unrelated work on the machine.

## Linux images

The synthetic fixtures ran on an Apple Silicon Mac with Docker Desktop, Engine 29.9.2, Buildx 0.38.1 and BuildKit 0.34.0 on 15 December 2026. Docker reported a guest memory capacity of 8,319,504,384 bytes. Peak guest memory per build remains unknown. No private application, remote worker or CI job was involved.

### Planning and compatibility

Run [the offline check and Docker comparisons](../README.md#test-the-linux-fixtures) after compiling the release binary. The offline test denies network operations using macOS `sandbox-exec`. It planned both workloads and listed 10,000 files of 128 bytes each plus two control files. Five CLI invocations including startup and JSON output took 153.7, 151.3, 145.8, 149.6 and 145.2 ms. The median was 149.6 ms against a two-second target.

The [reference check](../tests/image_reference.py) compared both ignore-file cases and both application file lists with Docker’s default frontend. SQLite selected nine application files and PostgreSQL ten, excluding frontend controls. For the scratch example, an independent Python reader checked descriptor sizes, digests, the uncompressed layer, file bytes, UID, GID, mode and runtime configuration. BuildKit and the local writer agreed after aligning the default working directory and search path.

### Runtime checks

The [Linux smoke checks](../tests/phase_d.py) built `runtime` from the [web Dockerfile](../fixtures/sqlite-web/Dockerfile) and the [suite Dockerfile](../fixtures/postgres-suite/Dockerfile). Both pin the same Node base by digest. Each image passed on native Linux ARM64 after a fresh pull and no-cache build. Docker inspected and ran the exact verified manifest with networking disabled. SQLite checked six routes and reopened a published record. PostgreSQL rendered text with a native module, wrote and read a cached PNG, applied one migration, ran two assertions and checked the health endpoint. Both ran without root permissions.

Negative runs removed the cover image or the DejaVu font in a disposable build, supplied an incorrect version, required the wrong Node architecture and verified the exported layout against the wrong platform. All eight failed at the expected checks. The Apple Container and standalone buildctl command tests use substitute executables. Neither those tests nor ARM64 execution establish AMD64 compatibility.

### Apple Container and standalone BuildKit

The [paired image driver](../tests/measure_images.py) accepts one explicit worker. Build the release CLI first. The [offline replay](../tests/test_measure_images.py) uses simulated worker executables and tiny OCI exports. It covers both fixtures, including edits that preserve timestamps.

```sh
python3 -B tests/test_measure_images.py --release-smoke
```

Only run the following against approved live workers after reviewing both Dockerfiles. They may download dependencies, start a VM and populate caches. Use an independent BuildKit endpoint and separate cache domains for unrelated users. Set `BUILDKIT_SOCKET` to an absolute Unix socket path.

```sh
python3 -B tests/measure_images.py --worker apple --scenario warm --runs 20
python3 -B tests/measure_images.py --worker buildkit --socket "$BUILDKIT_SOCKET" --scenario edited --runs 6
python3 -B tests/measure_images.py --worker apple --scenario preserved --runs 1
python3 -B tests/measure_images.py --worker buildkit --socket "$BUILDKIT_SOCKET" --scenario preserved --runs 1
```

Run each provider under `warm`, `edited`, `preserved`, `pull` and `no-cache`. The initial direct-led pair stays separate. The preserved case primes both routes with a fixed-width comment, changes its bytes, restores the exact timestamp and requires fresh context and approval digests. One pair can reveal stale content. Use at least 20 measured pairs for warm p95 and at least five for each other comparison. For balanced order choose even counts. Fresh base resolution and disabled caching do not establish a cold worker. Measure cold starts on separately provisioned clean workers.

The direct clock includes export and a separate CLI verification. NativeBuild includes staging, export, image verification and publication. Both Apple routes include a unique tag, image save and tag deletion. Both BuildKit routes use separate approval-scoped local names on the same worker. Cached layers can favor the second route. After timing, the [fixture reader](../tests/image_fixture.py) checks launch settings, selected file bytes, ownership and permissions, the web bundle, PostgreSQL ARM64 executables, font, migration and data link. Different manifest digests remain visible. Missing assets or mismatched fixture results invalidate a pair. The report includes foreground process-tree samples at 100 ms on macOS and flags median overhead above 5%. Measure VM startup, guest memory and runtime behavior separately. See the [live results and limits](benchmarks.md#docker-free-image-exports).

Run the [cancellation check](../tests/check_image_cancel.py) only on the approved worker. It requests uncached builds, waits for the `RUN npm ci` step in plain progress, sends SIGTERM to NativeBuild and checks the exit status, diagnostic and empty output directory. Compare the Apple image list before and after the check. A cancelled client alone cannot establish that the guest stopped doing work.

```sh
python3 -B tests/check_image_cancel.py --worker apple
python3 -B tests/check_image_cancel.py --worker buildkit --socket "$BUILDKIT_SOCKET"
```

### Verify one-shot Apple containers

Build the release CLI and [replay the runtime offline](../tests/check_runtime_offline.py) before using a live service. The simulator runs in a private directory. It checks stale approvals, changed images, invalid settings, ownership, guest exit codes and cancellation.

```sh
cargo build --locked --release
python3 -B tests/check_runtime_offline.py
```

Only run the following with approval for the trusted fixtures, Apple Container service and selected builder. They can start VMs, download dependencies and populate local caches. Use Apple Container 1.7.1 on Apple silicon. The [smoke driver](../tests/check_container_run.py) builds disposable copies of both fixtures with an isolation probe. It checks the healthy reports, wrong manifest and platform, then three damaged cases per fixture. A damaged image must fail with its expected diagnostic. Each guest has temporary storage and loopback networking only.

```sh
python3 -B tests/check_container_run.py --worker apple
python3 -B tests/measure_container_run.py --worker apple --pairs 2
```

For the smoke check only, `--worker buildkit --socket "$BUILDKIT_SOCKET"` selects a separately approved builder. Execution still uses Apple Container. Compare image and container inventories before and after the check.

The [paired driver](../tests/measure_container_run.py) builds one healthy layout per fixture. Each side verifies the same layout, imports an image under a new name, boots the fixture and removes temporary resources. Direct Apple uses `run --rm`. NativeBuild creates and inspects the instance before attached start. Both routes require the isolation marker and the expected final report. The first observable success report gives an upper bound on time to health. Wall time includes cleanup. Build, review and post-run plan checks are outside the comparison. Change the even pair count to 20 for a first p95 reading. The direct driver runs only the bundled fixtures. See the [pilot results](benchmarks.md#verified-container-runs).

### Verify Apple service recovery

Build the release CLI and run the [offline simulator](../tests/check_service_offline.py) first. It uses private fake runtime state across separate CLI processes. It includes a late image registration after controller death, interrupted deletion, duplicate starts, changed identities, concurrent stops and execution approvals.

```sh
cargo build --locked --release
python3 -B tests/check_service_offline.py
```

The [live rehearsal](../tests/check_service.py) needs explicit approval for Apple Container 1.7.1 and its builder on Apple silicon. It may download dependencies, populate caches and run two isolated VMs together. Record the original service and builder states, inventory image names and digests, and list all instances before starting the check. The driver expects both the service and builder to be available. It leaves management of those two processes to the operator.

```sh
python3 -B tests/check_service.py --worker apple
```

The driver replaces the default smoke command in a disposable SQLite web fixture with an HTTP server that delays readiness by 1.5 seconds. Check the synthetic log marker is masked, a restart changes the boot identity and a second stop is harmless. Interrupt the NativeBuild process between guest launch and readiness. Require recovery of the same instance and verify a second guest survives removal of the first. Compare inventories after cleanup and restore the original worker and service states. Investigate any retained state before deleting a failed rehearsal's private checkout.

For timing, sample each foreground invocation with [process_usage.py](../tests/process_usage.py) at 100 ms. Separate review, build, import and start, readiness polling, execution and cleanup. For an active stop, `acknowledged_ms` runs from lifecycle dispatch through persisting the stopping state, including lock acquisition and inspection. `shutdown_ms` covers the runtime stop request and confirmation of stopped state. Apple receives SIGTERM with a three-second timeout. The command prints both fields on completion. Exclude repeated stops from both distributions. Report total command wall time separately, including startup and final persistence. The [first rehearsal](benchmarks.md#apple-service-recovery) does not establish a p95. For qualification, check for leftover instances, tags, service records and listeners after each of 100 cycles:

```sh
python3 -B tests/check_service.py --worker apple --cycles 100
```

### Verify service scheduling

The [offline checks](../tests/check_service_scheduler.py) use a private simulated runtime and a real Node process for native work. No VM, Docker daemon or registry is required. Run on a disposable checkout with a current release binary and Node on the path.

```sh
cargo build --locked --release
python3 -B tests/check_service_scheduler.py
```

For [static scheduling overhead](../tests/measure_service_scheduler.py), provide an earlier trusted release built on this machine with the same toolchain. The comparison uses the one-module scheduler fixture, three isolated state directories and identical one-slot settings. It compares the earlier binary, the current binary and the current binary with one simulated service reservation. Run all six execution orders equally often. Each condition gets one untimed warmup. The driver validates every output file, request ID, child count, guest identity and final cleanup. It prints aggregate JSON.

```sh
python3 -B tests/measure_service_scheduler.py --baseline "$previous_nb" --rounds 60
```

Wall time includes one release CLI process and its build through exit. Inspection, service creation, status checks, artifact validation and final cleanup are outside the timed interval. Report admission separately from process startup and end-to-end wall time. Use 10 ms foreground samples and record any missed samples. The [first comparison](benchmarks.md#service-scheduling-overhead) covers scheduler accounting only. For live qualification, run the [mixed matrix](intelligent-task-scheduler.md#experiment-matrix) for 60 minutes and report guest, host and foreground usage separately.

### Verify checkout networking

Build the release CLI and run the [offline network checks](../tests/check_network_offline.py).

```sh
cargo build --release --locked --offline
python3 -B tests/check_network_offline.py -v
```

The tests use separate checkout directories, a private scheduler and a simulated Apple CLI. One test holds a temporary loopback socket. No guest or DNS server runs. The tests cover approval changes, alias conflicts, two concurrent requests for one port, loss of a create response, cleanup of a rejected guest and drift in a running attachment. A successful lookup must use a single instance inspection and a single network inspection.

For [live qualification](containerization.md#nb-39--isolate-networks-and-resolve-service-names), use explicitly approved disposable services on Apple Container 1.7.1. Record the macOS version, DNS settings and Local Network permission. Leave host resolver settings unchanged.

1. In two checkouts, start a server named `db` with the same alias and a separate peer on each [checkout network](../README.md#connect-services-in-one-checkout). Give the servers distinct response bodies and different loopback host ports.
2. From each peer, query both the short and qualified names. Check the returned IP against `container resolve`. Verify the response body over TCP. Test cross-checkout addresses directly and require connection failure. Report name visibility separately from network reachability.
3. Use `container endpoint` to probe each service from the Mac. Restart one server and repeat the checks. Remove all test resources and verify that the ports are free and the original runtime inventory is intact.
4. Alternate 100 matched DNS lookups and HTTP probes per route with the direct runtime. Keep guest work, runtime settings and probe clients identical. Measure CLI discovery separately. Report wall time, p95, wrong destinations, failures and process-tree CPU and RSS low, median and peak. Report guest usage separately. Investigate p95 overhead above 10%. Any wrong destination or leaked listener fails the run.

### Verify service storage

Run the [storage checks](../tests/check_volume_offline.py) with the release CLI. Run the separate [SQLite comparison](../tests/measure_volume.py) on an idle Mac with the system SQLite CLI. Both commands use private temporary directories and disposable data. Neither needs a running container service.

To compare backup and restore of a stopped PostgreSQL cluster with `cp`, run the [PostgreSQL comparison](../tests/measure_volume_postgres.py) with `--postgres-bin PATH`. Point it to a directory that contains `initdb` and `postgres`.

```sh
cargo test --locked --offline --bin nativebuild runtime::volume
cargo build --release --locked --offline
python3 -B tests/check_volume_offline.py -v
python3 -B tests/measure_volume.py
```

The simulator records the host paths passed to Apple. The test writes a real SQLite database to the managed directory and checks its contents after a simulated restart. It compares rows, schema, integrity, user version and migration history after restore. A duplicate-key error rolls back a migration on the copy. A separate restore hits a process-local file size limit during staging. Verify that only the original remains visible and that a retry succeeds.

The [copy implementation](../src/runtime/volume/tree.rs) checks relative paths, types, permission bits and file bytes. It refuses links, special files, device changes, nonempty directories without owner write and search access, more than 500,000 entries or more than 64 nested directories. Owner IDs, timestamps, ACLs and extended attributes are outside the backup format. Only use detached, quiescent data. A forced process kill can leave a hidden staging directory. Never treat a staging directory as a completed backup.

The timed comparison builds a fixed, closed database and checks every output. It alternates which route runs first over eight pairs after one warm-up pair. Report separate command wall times, low, median and peak process-tree CPU and RSS, logical and allocated disk growth, failed commands and missing samples. Compare against the [recorded SQLite runs](benchmarks.md#sqlite-volume-backup-and-restore). Investigate median overhead above 10%.

The [PostgreSQL check](../tests/check_data_live.py) needs permission to use Apple Container and its builder. It also checks that two projects cannot reach each other's database.

```sh
python3 -B tests/check_data_live.py --worker apple
```

For [live verification](containerization.md#nb-40--preserve-data-across-restarts), use separately approved disposable services. Verify that the guest can create and sync a file at `/data` as UID 1000. Require a write to fail on a host-writable test file at `/source`. Check the original file from the host. Restart and recheck both paths. For SQLite and PostgreSQL, shut down cleanly, detach, back up and restore into a fresh volume. Compare the database and migration state before and after a failed migration. Record import times separately. Confirm cleanup leaves no temporary guests, volumes or listeners.

### Verify the offline Compose preview

Use the [bundled stack](../fixtures/compose/compose.yaml) and the [version 1 cases](containerization.md#compose-preview-compatibility-v1). Build the release CLI with the locked dependencies available locally. No container tools or running services are needed.

```sh
cargo test --locked --offline --bin nativebuild compose::
cargo build --release --locked --offline
python3 -B tests/check_compose_offline.py -v
python3 -B tests/measure_compose.py
```

The [CLI checks](../tests/check_compose_offline.py) use disposable inputs, a private home and an empty tool search path. On macOS, the sandbox denies network access, writes, child processes and other executables. The checks compare the private directory before and after each call, assert the selected graph and error locations, and look for a synthetic private value in both output streams. Other Unix systems run the CLI checks without the macOS sandbox.

The [macOS driver](../tests/measure_compose.py) creates 100 services with 99 dependencies, a loopback port per service and an interpolated value from `.env`. It checks every service, port and edge, dependency order, environment source, redaction and stable output. One warm-up precedes 30 independent launches. Time sandbox launch through CLI exit, including JSON output. Exclude fixture setup, validation and cleanup. Record wall time low, median, nearest-rank p95 and peak, process-tree CPU and RSS low, median and peak, sample counts, missed readings and commands without samples. Investigate p95 above 500 ms. A changed input, state write or inconsistent plan fails the run.

Run `python3 -B tests/check_compose_reference.py` on a Mac with Docker Desktop installed to compare the plans with Docker Compose. The engine can stay stopped.

For the separate reference check, use a dedicated host with a recorded Docker Compose version. Use only synthetic inputs and a controlled environment. Capture `docker compose config --format json` for default discovery, ordered overrides, explicit file selection, enabled profiles and service targets. Compare effective commands, interpolation results, dependency conditions, mounts, aliases and ports as well as the service set. Normalize generated project prefixes and the absolute fixture root. Keep raw values out of the public report. Replay sanitized expectations with Docker absent and record every mismatch. Offline timing alone cannot establish reference parity.

### Verify stack reconciliation

Run the [stack](../tests/check_stack_offline.py), [one-shot](../tests/check_stack_jobs.py), [replacement](../tests/check_stack_replace.py) and [recovery](../tests/check_stack_recovery.py) checks against the release CLI. Each installs an isolated Apple CLI simulator in a temporary directory. They use synthetic OCI layouts and disposable checkout registries. No installed container runtime or registry access is needed.

```sh
cargo test --locked --offline --bin nativebuild compose::reconcile
cargo test --locked --offline --bin nativebuild stack_
cargo build --locked --release --offline
python3 -B tests/check_stack_offline.py -v
python3 -B tests/check_stack_jobs.py -v
python3 -B tests/check_stack_replace.py -v
python3 -B tests/check_stack_recovery.py -v
python3 -B tests/check_stack_rehearsal.py -v
```

Check that review leaves the filesystem unchanged. Reject unpinned images, stale digests, unsupported settings and impossible budgets before calling a runtime. Verify that every dependency is ready before its consumer starts. After an unchanged `up`, compare instance identities and creation counts. Interrupt `down` during a stop and verify that the next invocation finishes teardown without repeating a completed removal.

Exercise a failed job, cancellation during attachment, delayed shutdown and failure after a successful job. Confirm that rollback preserves existing guests and managed data. Retry the failed plan and require explicit review before any migration can run again. Confirm the final simulated inventory, registry and guest call counts. The simulator tests do not measure VM startup, actual guest isolation or database durability.

For replacement, change the leaf image and preserve its dependency's identity. Reject an approval bound to an earlier guest. Fail startup and the final readiness probe separately. Reserve aliases until guest deletion. Interrupt rollback while deleting the candidate and recreating the previous guest. Verify the restored image, identity and port reservation. Kill the disposable controller after stop, start and delete. Hide the new layout, review recovery and verify the surviving guest, tags, reservations and final teardown. Include changed ownership and a committed candidate that exits before recovery.

For [live qualification](containerization.md#nb-42--reconcile-a-stack), use disposable data and matching hardware, software versions, images, readiness criteria and scheduler capacity. Record cold and warm starts, unchanged `up`, a single-service change and teardown separately. Check identity retention, rows and migration history, failure cleanup, endpoint responses and full-suite results. Count guest recreations. Record wall time and process-tree CPU and RSS low, median and peak, with VM usage separately. Keep simulated runs out of the comparison.

### Test application DNS offline

The [Apple networking guide](https://github.com/apple/container/blob/1.7.1/docs/networking.md#container-to-container-networking) describes the bare-name limitation on custom networks. The [first live run](benchmarks.md#disposable-apple-stack) also failed to resolve a qualified name from a guest. Test the separate application path locally with the release CLI and Node.

```sh
node --test tests/guest_dns.test.mjs
python3 -B tests/test_stack_images.py -v
python3 -B tests/check_stack_rehearsal.py -v
```

The [responder tests](../tests/guest_dns.test.mjs) use in-memory packets and an ephemeral UDP port on IPv4 loopback. They check short and checkout-qualified names, zero TTL, updated and removed records, an unknown checkout, missing IPv6 records, invalid packets and a missing resolver address. The image tests syntax-check the generated programs with a mock builder. The [CLI simulator](../tests/check_stack_rehearsal.py) checks mount boundaries, discovery before migration, replacement and teardown. It injects a wrong database answer and verifies cleanup before any job runs. None of these checks boots a VM or measures guest startup.

### Compare a small stack with Docker Compose

Start Apple Container, its builder and Docker Desktop. Then run `python3 -B tests/measure_stack_compose.py --allow-live --pairs 6`. The driver builds three images, loads the same images into Docker, and alternates the order of both routes. It removes its services, containers and Docker image tags afterward. Use an even number of pairs. Add `--previous PATH` to alternate with an earlier NativeBuild release instead of Docker Compose.

### Rehearse a disposable Apple stack

Use the [live driver](../tests/check_stack_live.py) only with approval to run Apple Container and its builder on a supported Mac. Build the release CLI first. Record the original runtime and builder states, guest inventory, image tags and digests, networks and listeners. Have the runtime and builder running before the check. The driver leaves those daemons under operator control. Builds can download dependencies and populate caches, including layers with a disposable synthetic login. Never use real credentials or publish these layouts.

For future [NB-39 qualification](containerization.md#nb-39--isolate-networks-and-resolve-service-names), use the default mode to check service names. Run `python3 -B tests/check_names_live.py --allow-live` to check two checkouts that share a service name. The [current phase](roadmap.md#delivery-plan) defers networking. Local builds and test suites can skip this rehearsal.

```sh
python3 -B tests/check_stack_live.py --allow-apple-stack
```

The driver builds and verifies five local Linux ARM64 layouts. It starts PostgreSQL and a web guest with two workers on a private host-only network, publishes one loopback web port and compares the guest's lookup of `db` with the live attachment. A lookup failure ends the run before migration. Keep the failed result. Leave host DNS unchanged.

To exercise SQL and HTTP independently of DNS, run the separate address check.

```sh
python3 -B tests/check_stack_live.py --allow-apple-stack --verified-addresses
```

This mode exposes only the verified database and API addresses in a read-only guest directory. The web guest must read the exact addresses via reviewed `exec` commands. This mode cannot qualify guest DNS. Neither mode changes how ordinary projects connect to services.

For a separate application DNS rehearsal, include the extra resolver guest in the approval. This path has only been checked offline.

```sh
python3 -B tests/check_stack_live.py --allow-apple-stack --application-dns
```

This mode builds a sixth image. The [fixture resolver](../tests/guest_dns.mjs) binds UDP 1053 on its private IPv4 interface. No DNS port is published on the Mac. Only the resolver mounts the verified database and API records. Migration, API and web clients mount just the resolver address. Both directories are read-only inside the guests. The Node clients query the checkout-qualified service name explicitly. The web probe checks both names against `container resolve` and requires a negative answer for an unknown name. The resolver never forwards queries. It serves only this disposable stack's current records and has no automatic update mechanism for unrelated service restarts.

Keep the application DNS run separate from `--verified-addresses` and the default guest system lookup. The two flags are mutually exclusive. No mode retries with another lookup method. A successful application query cannot establish that `getaddrinfo` or unmodified applications work.

After discovery, require one successful migration, rejection of an invalid row, two sales rows and a total of 325 cents through web, API and PostgreSQL. Inspect service identities, states, logs and endpoint. Repeat `up` without replaying the migration, replace only the web image and require the new response version with unchanged data. Check both `down` operations, an empty scheduler and registry, and a closed listener. If cleanup fails, use the retained private state to recover and tear down the owned resources. Compare the final runtime inventory with the baseline and restore the original daemon states. Keep temporary paths, logs and identifiers private.

### Compare independent service starts

Use the release CLI and the isolated Apple CLI simulator on macOS. Run the [concurrency checks](../tests/check_stack_parallel.py) first. Two simulated start commands must be waiting at the same time with separate heavy queue entries. Check the serial limit, health ordering, a port held by another checkout, a scheduler change between waves, interruption and rollback.

```sh
cargo build --locked --release --offline
python3 -B tests/check_stack_parallel.py -v
python3 -B tests/measure_stack_parallel.py --pairs 4
```

The [paired comparison](../tests/measure_stack_parallel.py) uses two independent services, one synthetic OCI layout, a single checkout and a static scheduler with two heavy slots. It alternates which worker count runs first. Each timed `up` starts with an empty guest inventory. Measure from the approved CLI launch through exit, including plan revalidation. Initial review, inventory checks and approved teardown are outside the timed interval. Require two running guests and two retained claims, then verify an empty queue and runtime inventory after teardown.

Report low, median and peak wall time per worker count, the paired differences and pooled foreground process-tree CPU and RSS sampled every 10 ms. Include missed samples. The timed simulator uses no startup barriers or added delays. It exercises CLI coordination, local file work and subprocess launches. VM boot, networking and application startup need separate live measurements.

### Paired image builds

The [benchmark](../tests/measure_images.py) uses a temporary copy per fixture and a unique comment edit per pair. It alternates which route goes first in a randomized balanced sequence. Both routes use the same local worker, platform, target and base digest. One warmup pair is excluded. The direct export includes Buildx startup, context and archive export. The verified direct time adds a separate invocation of `verify-image`. NativeBuild includes approval validation, staging, worker checks, export, verification and publication. Timings exclude initial review, image import and runtime checks.

This sample used `--runs 4` with seed `10989240645353291426`. All eight pairs produced identical manifest digests. The second route benefits from the first route's cached layers. Each route went first twice per fixture. A larger run with separate, equivalently primed workers would be needed to establish an end-to-end speed improvement.

| Fixture | Direct export | Direct with verification | NativeBuild with verification | Median overhead |
| --- | ---: | ---: | ---: | ---: |
| SQLite | 1,304 ms | 3,485 ms | 3,697 ms | +6.10% |
| PostgreSQL | 1,865 ms | 4,925 ms | 5,176 ms | +5.08% |

Both exceeded the 5% overhead target. Verification includes extraction into private staging, decompression, tar checks and hashing. NativeBuild also starts a separate Docker version probe, copies the filtered tree and checks worker identity. In a separate six-probe sample the Docker version command took a median of 19.5 ms. The remainder of the difference has not been isolated. The data does not justify expanding the local Dockerfile subset.

| Fixture | Included bytes | Buildx context messages, direct | Buildx context messages, NativeBuild | Direct OCI archive | Apparent cache misses, first / second |
| --- | ---: | --- | --- | ---: | ---: |
| SQLite | 26,411 | 159 B + 359 B | 159 B + 25.98 kB | 86,171,136 B | 1 / 0 |
| PostgreSQL | 23,448 | 304 B + 615 B | 304 B + 22.80 kB | 128,901,120 B | 2 / 0 |

The progress messages are rounded payload estimates. They exclude transport overhead. The benchmark counts numbered non-base steps that finished without a cache hit. The experiment with a stable per-project [Buildx synchronization key](upstream.md#apple-container-and-buildkit-exports) reduced SQLite’s second message to 359 B, but the worker reused stale content after an equal-size edit that preserved the timestamp. The final implementation keys synchronization by approval digest. This costs a larger transfer on edits and passes the regression test for new content at a preserved timestamp.
