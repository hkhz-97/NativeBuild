# Baseline measurements

Use one private copy of this sheet per project and platform. Keep run IDs, paths and logs out of the public tree. Read an existing completed CI run. Recording a baseline never requires a new deployment.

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
| `cleanup_ns` | Snapshot disposal after a recorded task, process group shutdown, database teardown, image staging removal and artifact rollback |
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

The [NB-32 pilot](workflow-pilot.md) compares a two-group SQLite workflow on macOS. Run the [functional rehearsal](../tests/workflow_pilot.py) first. Use an installed standalone `herdr-ci` with private queue support for the reference. The [comparison driver](../tests/measure_pilot.py) creates separate homes and uses only copies of the bundled fixture.

```sh
trial=$(mktemp -d "$PWD/target/pilot-XXXXXX")
python3 -B tests/measure_pilot.py --binary "$PWD/target/release/nativebuild" \
  --herdr-ci "$(command -v herdr-ci)" --runs 20 --output "$trial/report.json"
```

The local trial on 16 December 2026 used a 16 GiB Apple M5, macOS 27.2.1 and Node 26.12.1. Five routes rotated their starting order. Each ran five times with fresh state, once to warm the persistent state, 20 times unchanged and 20 times with a changed value, HTTP assertion and expected output digest. Each run created fresh services and databases. Fresh state includes a new home and any first-use interpreter caches. OS disk caches were uncontrolled.

The clock includes CLI startup, a fresh inspection and approval lookup for every NativeBuild request, queueing, execution, validation by the CLI and synchronous cleanup. Direct Node and the external queue start in prepared checkouts. Initial fixture copying, the driver's independent checks and deletion of test directories sit outside the clock. Feedback is the first readiness line after both services respond. All 225 timed requests completed the same seven stages with two matching test identities, no skips and the expected bytes for each revision.

| Route | Fresh median | Warm median (low–peak) | Warm p95 | Edited median | Warm feedback | Warm queue median |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Direct Node | 113.1 ms | 114.3 (111.2–133.4) ms | 124.1 ms | 114.1 ms | 93.1 ms | None |
| Herdr CI | 337.1 ms | 162.3 (158.0–201.1) ms | 167.1 ms | 163.1 ms | 136.6 ms | 1 ms |
| NativeBuild legacy | 121.7 ms | 122.3 (119.3–161.6) ms | 132.6 ms | 124.1 ms | 100.1 ms | 0 ms |
| NativeBuild static | 125.6 ms | 122.8 (121.2–130.2) ms | 128.6 ms | 124.7 ms | 100.3 ms | 1 ms |
| NativeBuild adaptive | 123.7 ms | 124.8 (122.0–134.4) ms | 130.7 ms | 123.7 ms | 102.1 ms | 1 ms |

Static scheduling took 24.3% less time than the external queue at the warm median and 23.5% less after edits. Direct Node took 8.6 ms less than static on warm runs. The supervised child occupied 112.7 ms of the static median and inspection took 3.2 ms. The queue comparison includes the installed launchers and their startup costs. The workload has no npm install, external database process, VM or competing jobs.

The initial static trial spent 2.73 ms in admission at the warm median. A 12-run diagnostic isolated repeated PostgreSQL searches on the host's 37-entry executable path. Restricting that search to integration tasks and workflows with an integration stage lowered the diagnostic median from 2.77 to 0.96 ms. The final paired static admission cost above legacy was 0.93 ms at the warm median and 1.00 ms at p95. Adaptive added 0.98 ms and 1.17 ms respectively. The five fresh trials still added 1.17 ms at the static median and 1.14 ms for adaptive, above the 1 ms target. Keep cold admission and sustained qualification open in NB-33.

The driver sampled six additional runs per route at 10 ms intervals, repeating the final edit with warm state. Sampling covers the run command and its descendants. Inspection is timed separately and excluded from these samples. One logical core equals 100% CPU. RSS can include shared pages twice. Short peaks and startup transitions may be missed. Pressure stayed normal at the recorded boundaries and swap use fell by 8 MiB.

| Route | Samples | CPU low / median / peak | RSS low / median / peak |
| --- | ---: | ---: | ---: |
| Direct Node | 66 | 90.8 / 100.0 / 216.8% | 1.61 / 13.45 / 82.75 MiB |
| Herdr CI | 103 | 77.2 / 99.8 / 220.5% | 0.14 / 20.97 / 101.91 MiB |
| NativeBuild legacy | 69 | 85.5 / 100.0 / 226.5% | 4.77 / 11.78 / 86.72 MiB |
| NativeBuild static | 72 | 81.1 / 99.9 / 225.0% | 4.98 / 14.22 / 87.41 MiB |
| NativeBuild adaptive | 76 | 29.0 / 99.8 / 222.2% | 4.98 / 9.92 / 86.25 MiB |

The separate failure rehearsal rejected a known failing edit on both routes. A service loss, an incorrect migration and a worker failure failed the native run. Missing tests, extra skips and mismatched bytes produced incomplete results. One stop during live service operation took 361 ms through CLI exit. This is a single active stop, separate from the queued cancellation budget. The original queue passed again after drain.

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
```

Choose one edit mode per comparison. Use the first pair to populate compiler caches. The driver changes the input before each pair and rejects unchanged approvals, reused outputs and stale results. It removes its temporary inputs on exit.

- `--edit-asset` writes a temporary file in an existing `public` directory and checks its SHA-256 digest in each output.
- `--edit-route` adds a temporary static GET route under `app` or `src/app`. It changes an imported TypeScript value without changing the file size and checks the exported response body in both standalone builds. Use a Next.js App Router project that supports `force-static` and emits a `.body` file for the route. The extra route changes the workload, so compare timings within the same mode.

If npm changes an approved input during a pair, discard that comparison. Check for changes to `tsconfig.json` or newly created directories outside `.next`. Even an empty top-level `cache/` directory changes the approval. Reproduce the expected starting layout in a fresh disposable copy before rerunning both commands.

NativeBuild rows also report preparation, dependency setup, stage durations and compiler cache restoration when available. Subtract the build stage from `total_ms` to estimate time spent on inspection, workspace preparation, dependency setup, publication and cleanup. The timeline ends before snapshot removal. Subtracting `prepare_ms` and `timeline_ms` from `wall_ms` gives a rough estimate of startup and cleanup together. Use the full process time for comparisons.

Use a fresh disposable copy per command. With `test-threads` or `verify-threads` both runners use isolated Vitest threads and a new Node compile cache per invocation. Compare those rows with the project defaults to distinguish a worker configuration improvement from a runner improvement. Keep V8 coverage measurements separate.

Verification comparisons require a generated application task with `application: true` and `database: false` in the inspection result. The driver runs the project's npm scripts for lint, type checking, tests and build in sequence. It adds the four process times and compares them with one NativeBuild verification including inspection. Each pair must agree on test identities, outcomes, route maps and public file hashes. Use a separate comparison with a new database for each runner when verification requires migrations.

If test titles contain UUIDv4 tokens, the reports include `uuid_v4_titles` and a diagnostic digest that ignores only those tokens. A matching diagnostic digest can explain generated titles. The exact test comparison still fails, even when counts agree.

With `build-reuse`, npm runs the build on every pair. The summary groups actual NativeBuild compilations under `nativebuild` and validated hits under `nativebuild-reuse`. Check the group counts and compare hits only as a measure of time to retrieve unchanged output. Report the first compilation cost, including hashing, alongside the hit time. Use `--task build` for repeated compilation comparisons.

If Next.js rewrites `tsconfig.json` during the first npm build, the previous approval expires. Review the generated configuration, prepare a fresh disposable copy with that configuration and rerun. The first pair runs npm first. Later pairs alternate order and allow each tool to keep its own caches. Review the first pair separately from warm runs. Keep CPU load and worker limits comparable, and repeat on the same edit before drawing conclusions. A successful build comparison requires matching app route maps and public file hashes, a server entry point and nonempty static output. Boot each artifact separately to verify runtime behavior. Test comparisons check the selected command, assertion totals and the digest of file, test name and outcome. Generated titles containing random identifiers can change this digest across identical runs. Compare two direct runs to diagnose unstable names. Keep the strict comparison in place until the difference is understood. Database and service checks require separate comparisons on independently provisioned data.

Record command time, inspection time and combined time. For each, the driver samples process-tree CPU and resident memory every 100 ms and reports low, median and peak for execution and for the combined run. One logical core equals 100% CPU. Shared pages may appear more than once and short peaks may fall between samples. Include the cost of isolation and publication. A quicker affected result alone provides no evidence of a faster complete suite.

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

The [paired image driver](../tests/measure_images.py) accepts one explicit worker. The [offline replay](../tests/test_measure_images.py) uses simulated worker executables and tiny OCI exports. It covers edited and uncached Apple routes, warm and pull BuildKit routes and the existing Docker route for both fixtures.

```sh
python3 -B tests/test_measure_images.py --release-smoke
```

Only run the following against approved live workers after reviewing both Dockerfiles. They may download dependencies, start a VM and populate caches. Use an independent BuildKit endpoint and separate cache domains for unrelated users. Set `BUILDKIT_SOCKET` to an absolute Unix socket path.

```sh
python3 -B tests/measure_images.py --worker apple --scenario warm --runs 20
python3 -B tests/measure_images.py --worker buildkit --socket "$BUILDKIT_SOCKET" --scenario edited --runs 6
```

Run each provider under `warm`, `edited`, `pull` and `no-cache`. The initial direct-led pair stays separate. Fresh base resolution and disabled caching do not establish a cold worker. Use separately provisioned clean workers to measure cold starts. Verify VM startup, background usage and runtime behavior independently. With fewer than 20 pairs the driver leaves p95 unset.

The direct clock includes export and a separate CLI verification. NativeBuild includes staging, export, image verification and publication. After timing, the [fixture reader](../tests/image_fixture.py) checks launch settings, selected file bytes and permissions, the web bundle, PostgreSQL ARM64 executables, font, migration and data link. Different manifest digests remain visible. Missing assets or mismatched fixture results invalidate a pair. The report includes foreground process-tree samples at 100 ms on macOS and flags median overhead above 5%. Live qualification remains open.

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
