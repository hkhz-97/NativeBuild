# NativeBuild intelligent task scheduler

**Phase D3 · Scheduling, concurrency and resource management**

NativeBuild should schedule builds and checks across local CLI processes, projects and worktrees. The scheduler should keep interactive feedback fast, protect the machine from overload and reduce the time from the first request to the last completed job. Every required check must still run.

The [NB-22 baseline](measurement-template.md#scheduler-baseline) measures the original single-slot implementation. The CLI supports an [opt-in static queue](#static-scheduling), a [read-only policy preview](#3-configuration) and [optional macOS measurements](#cpu-and-memory). See the [static scheduler benchmarks](measurement-template.md#static-scheduler-benchmarks) for the concurrency and memory trade-off. The queue supports [fair ordering and strict FIFO](#ordering-and-fairness). The [adaptive strategy](#cpu-and-memory) can defer work under CPU or memory pressure. The ticket numbers identify reviewable changes. They do not refer to published issues. [Phase D3](roadmap.md#d3--task-scheduling) can start on the current CLI while NB-21 remains open. The [containerization plan](containerization.md#d5--run-and-schedule-containers) extends admission to long-lived services and VM resources in NB-38. Desktop work starts at NB-15 after NB-21, NB-33, and NB-45 pass. Phase F remains the pilot.

## Delivery order

Use NB-22 as the baseline. Build a static queue before enabling resource-based decisions. Keep adaptive scheduling optional until NB-33 demonstrates a benefit. The desktop client will use the same Rust scheduler as the CLI.

| Change | Depends on | Result |
| --- | --- | --- |
| NB-22 | Current CLI | Reproducible baseline and separate timing for each phase |
| NB-23 | NB-22 | Validated machine and project policies |
| NB-24 | NB-23 | Atomic reservations across processes and worktrees |
| NB-25 | NB-24 | Visible queue, cancellation and crash recovery |
| NB-26 | NB-25 | Wait before copying project files |
| NB-27 | NB-25 | Fair scheduling and bounded priority |
| NB-28 | NB-22 | Low-cost native CPU and memory measurements |
| NB-29 | NB-26, NB-27, NB-28 | Optional adaptive scheduling |
| NB-30 | NB-25, NB-27 | Queue controls and diagnostics |
| NB-31 | NB-26, NB-29 | Workflow coordination and safe handling of duplicate requests |
| NB-32 | NB-30, NB-31 | Independent execution of a complete reference workflow |
| NB-33 | NB-22 through NB-32 | Performance qualification and a decision on defaults |

NB-28 can proceed alongside NB-23 through NB-27. NB-26 and NB-27 can branch from the same accepted queue contract. NB-30 can proceed while NB-29 is under evaluation. Review configuration, CLI behavior, event compatibility and the pilot cutover before enabling them for users.

## 1. Starting point

With scheduling disabled, the CLI retains the original behavior.

- [The scheduler](../src/core/scheduler.rs) opens `heavy.lock` under the state directory and attempts to take one exclusive file lock. A blocked request checks cancellation and retries every 40 ms. Closing the file releases the lock.
- [Task execution](../src/task.rs) currently prepares the snapshot and validates approval before acquiring the heavy slot. Many waiting jobs can therefore incur preparation costs at the same time. The ordinary task permit is local to execution. Publication and snapshot cleanup happen later in the caller.
- The fast test path can escalate to a broader suite. [Delegated image builds](../src/image/plan.rs) also acquire a slot. The opt-in path covers both cases.
- [The timeline](../src/timeline.rs) records an active run as `running`. The current `queue_ms` field reports time spent obtaining the slot. Neither field alone describes the full wait, execution and cleanup lifecycle.
- [The existing application tests](../tests/app.rs) include a case that replaces a tool while a job waits. The new design must still reject that tool before executing project code.

The CLI still uses a single heavy slot by default. Allow an operator to raise limits after measuring their machine. Requests coordinate only when they use the same trusted state directory. The default is `~/.nativebuild`. An explicit `NATIVEBUILD_HOME` creates a separate coordination domain. Show that domain in diagnostics so isolated clients cannot accidentally claim machine-wide coordination.

## 2. Architecture and ownership

Use the invoking Rust process as the owner of its request. Keep the existing private SQLite timeline for coordination and history. Use operating system locks for ownership and crash detection. Avoid a resident scheduler process, an HTTP service, a Node helper and a second database. When all clients exit, scheduler CPU use and background process count should both be zero.

A lock alone is cheap but cannot explain ordering or allocate several resources atomically. A service could centralize those decisions at the cost of startup, IPC, upgrades and recovery. Start with short SQLite transactions plus locks and measure the result. Revisit the service option only if the measured cost of contention justifies it.

### Request lifecycle

1. Read the local policy and derive a conservative task classification without running project code. Check obvious argument errors before joining the queue.
2. Register a request with an owner, stable enqueue sequence and resource requirements. Try immediate admission in the same short coordination operation when the queue is empty.
3. If blocked, record the reason and wait without copying the project, installing modules or starting a worker. Release database transactions and unneeded descriptors before sleeping.
4. Reserve the complete set of resources atomically. Recheck cancellation before preparation and before spawning a child.
5. Create the private snapshot. Validate the approved source, task, tools, relevant configuration and worker identity. If the task now requires different resources, release the reservation and replan safely. Reject stale approval.
6. Run the approved command. Keep resource claims for any conflicting publication, rollback and cleanup. Wait for owned cleanup workers before reporting process completion.
7. Record the terminal outcome once, release claims and notify eligible waiters. Record cleanup failures separately from the result of the compiler or test runner.

Keep a direct path for read-only inspection, status, history and stop requests. A saturated build queue must never block the controls needed to diagnose or cancel it.

### Rust boundaries

| Owner | Responsibility |
| --- | --- |
| [`src/core/scheduler.rs`](../src/core/scheduler.rs) | Route legacy and scheduled requests, classify resources and revalidate the reservation |
| [`src/core/config.rs`](../src/core/config.rs) | Parse, validate and combine settings |
| [`src/core/queue/policy.rs`](../src/core/queue/policy.rs) | Choose the next request using a snapshot of active and waiting work and a monotonic timestamp |
| [`src/core/queue.rs`](../src/core/queue.rs) | Register requests, check eligibility, grant, promote, cancel, release and recover |
| [`src/core/lease.rs`](../src/core/lease.rs) | Prove ownership, track surviving workers and wake clients |
| `src/core/system/` | Platform measurements behind a small sampling interface |
| `src/timeline.rs` | Durable events, compatibility and bounded history |
| `src/task.rs`, `src/watch.rs`, `src/image/plan.rs` | Translate approved work into requests and hold permits across relevant stages |
| `src/main.rs` | User-facing commands and versioned JSON output |

The following contracts include proposed fields for workflow scheduling.

| Type | Required information |
| --- | --- |
| `TaskRequest` | Request ID, project, checkout, task class, priority, enqueue sequence, resource estimate, claims and optional workflow parent |
| `ResourceRequest` | CPU in millicores, memory in bytes, allowed worker count and named exclusive resources |
| `Admission` | Granted with a permit, waiting with a reason, or rejected with an actionable error |
| `Permit` | Owned locks, reservation ID and release operation scoped to the owning process |
| `WaitReason` | CPU, memory pressure, global limit, project limit, worktree conflict, exclusive resource, pause or earlier eligible request |
| `TaskState` | Queued, preparing, running, publishing, cleaning, passed, failed, cancelled, superseded or interrupted |

Use monotonic time for durations and timeouts. Use wall time for display and a database sequence for deterministic ordering. Give policy tests an injected clock and resource sample.

## 3. Configuration

Run `nativebuild scheduler config [PROJECT]` to preview a policy. It defaults to the current directory and task `build`. Use `--task` to check a different task. For example, try `nativebuild scheduler config . --task test-threads --workers 2 --priority low`.

The command returns JSON with `mode` set to `preview`. It reads the two policy files. For `verify` and `verify-threads` it also reads package metadata to infer the stage list and checks for SQLite fixture files where applicable. It runs no project code, writes no state and reserves no slots. The result marks `task_support` as `unchecked`. Use `inspect` to check actual task availability. Some profiles share task names but differ in worker support. The preview does not authorize execution. Only the machine policy can enable the queue and choose a strategy.

### Policy files

The machine file is `$NATIVEBUILD_HOME/config.json`, normally `~/.nativebuild/config.json`. Its directory and file must be owned by the current user, with no group or world write access. Keep the machine policy outside the project. The project file is `nativebuild.json` at the project root. Both files must be regular files with one link, at most 64 KiB each. Symbolic links, duplicate keys, unknown fields and invalid types fail validation. Missing files use defaults.

Example machine policy for a ten-core, 16 GiB laptop. This example leaves scheduling disabled so you can preview the limits.

```json
{
  "scheduler": {
    "enabled": false,
    "strategy": "adaptive",
    "max_concurrent": 4,
    "max_heavy": 2,
    "max_full_checks": 1,
    "max_per_project": 2,
    "max_priority": "high",
    "max_workers": 4,
    "cpu": {
      "reserve_cores": 2,
      "target_utilization_percent": 85,
      "adaptive_workers": true
    },
    "memory": {
      "reserve_mib": 3072,
      "max_usage_percent": 80,
      "pause_on_pressure": true
    },
    "queue": {
      "policy": "fair",
      "aging_interval_seconds": 60,
      "default_timeout_seconds": 3600,
      "max_pending": 100
    },
    "history": { "retention_days": 30 }
  }
}
```

Example project policy under that machine policy

```json
{
  "scheduler": { "max_concurrent": 2, "max_heavy": 1 },
  "tasks": {
    "typecheck": { "priority": "high" },
    "test": { "max_workers": 4 },
    "build": { "estimated_memory_mib": 4096 },
    "integration": { "exclusive": ["project-database"] },
    "verify": { "max_workers": 4 }
  }
}
```

### How the preview resolves settings

- `scheduler` shows machine settings. Defaults are `enabled: false`, the static strategy, four concurrent tasks, two per project, one heavy slot, one full check, normal priority and up to four workers. CPU and memory reserves default to zero. Adaptive workers default to off. Other defaults match the machine example. A reserve must leave at least one core or one MiB available. Percentages range from 1 through 100.
- `project` shows caps for this checkout. Only `max_concurrent`, `max_heavy` and `max_full_checks` can be reduced here. Each inherits the smaller applicable limit. The project concurrency cap cannot exceed the machine's `max_per_project`. Full checks cannot exceed heavy capacity.
- `task` shows the selected variant, its base task and any requested worker count. Define settings on the base task. For example, `test-threads`, `test-affected`, `test-files`, `test-files-in-place-compile-cache-threads`, `test-in-place`, `test-in-place-compile-cache`, `test-in-place-compile-cache-threads` and `test-in-place-compile-cache-threads-native-imports` inherit `test`. All in-place test variants reserve a heavy slot and hold the checkout lock during the test. Both file selection modes reserve a heavy slot. Only the isolated copy stages installed packages. A worker count must fit both the 1 through 4 range and the selected cap. An omitted worker request stays null. A task may also specify a positive memory estimate within the available budget and unique exclusive resource names.
- Priority increases from `background` to `low`, `normal` and `high`. Machine `max_priority` bounds both project settings and the values accepted by the CLI preview. The project example requires an explicit machine allowance for `high`. The queue accepts `fair` or `fifo`.
- `sources` identifies where each effective value came from. `machine_revision` and `project_revision` are SHA-256 digests of the exact file bytes, or null for a missing file. The preview reads both files afresh on each invocation.

JSON uses the existing parser. The direct `serde_core` dependency lets the resolver reject duplicate keys before a JSON object can overwrite them. The dependency was already in the lockfile.

### Static scheduling

Follow the [isolated trial](../README.md#try-the-static-scheduler) to enable `scheduler.enabled` in the machine file. The default strategy is `static`. Start with one heavy slot and one full-check slot. A full check consumes both. The machine limits concurrent jobs, heavy jobs, full checks, work per project, workers and pending requests. Project settings can lower the applicable caps and name exclusive resources. For a database used by several projects, declare the same `exclusive` name on every task that can use or restart it. All clients must share the same state directory.

An empty queue skips owner and ordering queries. The same SQLite transaction checks that the table is empty and registers the request. When there are existing requests, owner probes run outside the write transaction and the scheduler rechecks capacity before granting any claims.

Every admitted task counts against total capacity. Heavy work also claims its checkout. Linked Git worktrees share the repository cap and can use independent checkouts. Narrow checks can run during heavy work when the remaining capacity and other claims allow. The CLI also reserves known image destinations, worker endpoints, fixed ports, compiler and database resources as applicable. It cannot infer arbitrary resources opened by project code.

The scheduler checks the configured queue order before granting capacity, including for a new arrival. In fair mode a light task can pass a waiting heavy task. Static admission ignores CPU and RAM estimates. Worker caps reject unsupported requests without silently changing the selected worker count.

1. The CLI reads policy and tool identities, then tries to acquire all claims in one transaction. A blocked request gets a request ID and a reason. It has no snapshot or run ID yet.
2. On admission, the CLI rechecks policy revisions, checkout, tools, task and approval before execution. If any relevant input changed, inspect again. A recorded task receives a run ID. Image work can finish without a timeline run.
3. Use `queue cancel REQUEST_ID` while queued. A successful cancellation makes the waiting CLI exit with code 130. A timeout uses `queue.default_timeout_seconds` under `scheduler` and exits with an error. Neither creates a run before preparation. Once a recorded task is running use `stop RUN_ID`.
4. Unless `--no-wait` reserved the heavy slot in advance, a late broad Vitest fallback releases its narrow claims and waits again under the same request and run IDs. It rechecks inputs before running the wider suite. Other requests can use the released capacity.
5. The permit covers conflicting publication and cleanup. Active queue rows disappear after release. Completed run history stays in the timeline.

Drain clients before changing policy. New invocations read the new limits. Existing jobs keep their grants. To reduce concurrency while keeping resource exclusions, leave scheduling enabled and set both heavy and full limits to one.

## 4. Scheduling policy

### Task classes

Use the [task variant](../src/task.rs) and [image route](../src/image/plan.rs) to assign slots. The default `max_heavy` and `max_full_checks` are both one. A full check consumes one of each. Every non-instant request also counts toward the global and project limits. Claim conflicting resources independently of the slot counts.

| Class | Initial examples | Heavy slots | Full-check slots |
| --- | --- | ---: | ---: |
| Instant | Inspect, doctor, queue, history, stop | 0 | 0 |
| Light | Syntax and small local checks | 0 | 0 |
| Medium | `Task::Script`, standalone type checks, direct and related `Task::Fast` stages, SQLite preview, local scratch image packaging | 0 | 0 |
| Heavy | `Task::Build`, broad `Task::Fast` stage, application builds and tests including reuse and affected variants | 1 | 0 |
| Intensive | `Task::Integration`, application integration, SQLite journey and delegated image builds | 1 | 0 |
| Exclusive | `Task::Full`, application verification and SQLite verify | 1 | 1 |

Every `Task::App` variant requires one heavy slot, including threaded runs. Hold the workflow's slots once across its stages. Under the default policy, a build, verification and integration run must serialize even in independent projects. Raising the heavy limit allows unrelated work to proceed alongside an exclusive check when its other claims fit.

For ordinary `fast` requests, an [empty related selection](../src/node/fast.rs) can trigger a broad run. Release the narrow reservation and reapply for the complete claim set before the broad stage. Revalidate inputs after waiting. The [`--no-wait` contract](#7-cli-and-future-desktop-client) requires earlier reservation.

### Ordering and fairness

With `scheduler.enabled` set to true, choose `scheduler.queue.policy` in the machine file. See the [README example](../README.md#choose-the-queue-order) for project priorities.

| Policy | How the next request wins | Effect of a blocked head |
| --- | --- | --- |
| `fair` (default) | Highest effective priority, then project turn, then enqueue time and request ID | Independent work can use available capacity |
| `fifo` | Earliest enqueue time, then request ID | All later work waits. Priorities and aging have no effect |

Both policies enforce the same global, per-project, full-check and heavy limits, legacy lock and exclusive resources. Read-only inspection and controls stay outside the queue. An impossible request fails before registration. A broad test fallback starts a new wait with its original request and run IDs.

In fair mode each grant moves the remaining requests for that project behind the other waiting projects. New requests inherit their project's place. If the project has no pending request, it joins at the back. A job that cannot run does not prevent an eligible job from the same project using different resources. The scheduler checks eligibility, grants the complete claim set and updates the turn in one SQLite transaction.

Priority rises by one level per `aging_interval_seconds` of waiting, up to the machine's `max_priority`. The default interval is 60 seconds. An explicit project priority above the ceiling fails validation. Waiting times use the same monotonic clock across local clients. Approval and cancellation checks still apply to the winner.

After one additional interval at the ceiling a request qualifies for protection. The oldest qualifying request runs first when eligible. Until then, younger work cannot take its required keys or consume capacity that it will need. A worker holding a required key has to exit before the waiting job can start, so its slot can count toward the waiting job's future capacity. The same applies to a full check that must release its heavy slot. All new work must fit the current limits independently. The scheduler never interrupts an active job to satisfy an older request.

Protection assumes active jobs eventually release their resources. A surviving worker, a permanently busy legacy lock or a continuous stream of older-version clients can delay progress. The configured timeout and cancellation remain available. The [fairness trial](measurement-template.md#fair-scheduling) exercises bounded arrivals, a two-resource wait, cancellation and staggered project arrivals.

**Deterministic policy test.** Use two heavy slots, one full-check slot and one writer per checkout. A full check in X starts at time 0 and lasts 10 units. A full check in Y arrives at 1 and needs 5 units. A build in Z arrives at 2 and needs 3 units. A conflicting test in X arrives at 3 and needs 2 units. A build in K arrives at 4 and needs 3 units. With equal priorities and aging disabled for this example, the builds in Z and K can start at 2 and 5. The remaining jobs start at 10 and all finish by 15. Strict FIFO finishes at 18. This checks ordering only. It predicts no real build speedup.

### Resource isolation

Use distinct keys for repository identity, canonical worktree, output path, compiler cache, database cluster, container project, local port and worker trust domain. A directory name supplied by project configuration is insufficient as proof of resource identity. Keep worktree identity separate from the existing project hash and cache keys.

Acquire the whole claim set or none of it. Two different worktrees may run together when their output and service resources are independent. A database restart excludes all users of that cluster. A running preview retains its own resources. An isolated preview must remain responsive during unrelated checks.

### Service reservations

[Stack review](../README.md#start-independent-services-together) checks the selected services before dispatch. The upper bound in `runtime_slots` accounts for the requested workers, dependencies, machine worker cap and both machine and project heavy limits. Legacy execution, a named image-task exclusion, a one-shot job or a replacement limits startup to one slot. Adaptive review charges all persistent guests, at most one extra one-shot guest and one image task per startup slot. It reduces the slot count until that demand fits an otherwise idle machine. Each start still enters the ordinary queue, which checks current reservations and host pressure.

Independent starts in the same approved operation can share the Apple worker and checkout keys. The [queue](../src/core/queue.rs) requires the same checkout and a matching private attempt identifier. Service, port, volume and operator keys remain exclusive. Another controller cannot join the group. The stack holds an operation lease across the graph. Only admitted workers share the registry lock. If the scheduler changes after review, subsequent parallel starts fail and the controller rolls back guests created by this attempt.

[Apple services](../README.md#schedule-work-alongside-a-service) use one heavy `image` admission for staging, import, creation, boot and readiness. A queued start owns no resources. Admission reserves the worker, the checkout, any explicit keys and capacity for the guest in one scheduling decision. The startup client and its probes share this grant. A running service uses no concurrent, heavy or full-check slots. Native workflows keep their existing parent grant for all stages.

[Persistent volumes](../README.md#keep-service-data-across-restarts) use a `volume:NAME` key that applies to one checkout. Two services in a checkout that use the same volume wait for each other. Another checkout can use the same name at the same time, because its data is separate. A service created by an earlier release keeps its machine-wide key. Remove that service and start it from a new plan before another service in its checkout uses the volume. Stopping releases the scheduler claim. Before backup or data removal, remove all service records in the checkout that reference or reserve that volume. NativeBuild also checks retained claims if the service registry is missing.

The [reservation table](../src/core/queue/service.rs) lives in the same private SQLite timeline as the queue. The controller records a durable reservation before issuing start. The scheduler counts an admitted startup and its matching durable reservation only once for the VM, including during restart. It also deduplicates VM identities when summing capacity. Current Apple instances each have their own VM. The shared-identity case has synthetic coverage only.

- **Static scheduling** enforces slot limits and exclusive keys. A service can reserve a checkout database, a port, a volume name or a task's named key. These exclusions do not create or expose resources. Only clients using the same state directory and enabled scheduler participate.
- **Adaptive scheduling** adds 2,000 millicores and 2,048 MiB per guest to the ordinary startup estimate. It rejects a request that cannot fit on an idle machine before import. The fixed VM limits remain reserved until shutdown. They are conservative estimates of capacity. Actual VM consumption is unmeasured. Without reliable host measurements, an existing VM counts as ongoing heavy work for pressure checks.
- **Recovery** keeps the reservation if a client crashes, a probe fails or the runtime cannot establish ownership. A successful stop, verified removal or `container ps PROJECT` observing a stopped instance clears it. Queue recovery handles stale client leases independently. A process exiting outside NativeBuild may leave a reservation until the next inspection. No resident polling process runs.
- **Diagnostics** show a separate `services` array in queue and scheduler status JSON only while reservations exist. The phase is `startup` for provisional capacity and `retained` once the durable claim exists. Neither phase is a health report. Use `container ps` for health. `queue explain` can include `blocking_services` alongside blocking request IDs.

Upgrade every client sharing a state directory before relying on service accounting. Older clients can read the queue while ignoring the additional table. If upgrading with services already running, reconcile each checkout with `container ps PROJECT` first. The legacy heavy lock alone cannot enforce service exclusions. See the [offline tests and timing method](measurement-template.md#verify-service-scheduling).

### CPU and memory

The [adaptive strategy](../README.md#try-adaptive-scheduling) adds resource checks to the same queue. It is opt-in. The [static strategy](#static-scheduling) remains the default when you enable scheduling. Both strategies use the same worker approvals and slot limits. Adaptive admission can defer a new request. It cannot stop a running job, change a test selection or increase concurrency beyond those limits.

#### Reservations

The [resource plan](../src/core/queue/budget.rs) reserves CPU and RAM together. These estimates govern admission. NativeBuild does not enforce operating system limits on a running process.

| Resource | Machine budget | Estimate per request |
| --- | --- | --- |
| CPU | The lower of online cores minus `reserve_cores` and the target percentage of all online cores | One core per permitted test worker. Tasks without a worker cap reserve two cores for heavy work or one for light work. |
| RAM | The lower of physical memory minus `reserve_mib` and `max_usage_percent` of physical memory | `tasks.<name>.estimated_memory_mib` overrides the defaults of 256 MiB for light work, 1,024 MiB for heavy work and 2,048 MiB for a full check. |

One core equals 1,000 millicores. An estimate can consume the whole budget. NativeBuild caps its default estimates at that budget and rejects explicit memory estimates above it. A narrow `fast` check reserves the heavy estimate because it can expand to a broad suite. The broad stage must still obtain its heavy slot and checkout claim.

A request with an approved worker count keeps that count even when `cpu.adaptive_workers` is true. Current tasks have no approved range for changing the count during scheduling. The scheduler budgets for the configured cap. Test run details record `requested_workers` and `effective_workers`. A null request means the task used its own default. The existing worker limit still rejects requests over the cap.

#### Host readings and recovery

On macOS, the [host reader](../src/core/system/macos.rs) reads aggregate CPU ticks, free and inactive pages, the pressure flag and swap in use. The [decision logic](../src/core/queue/adaptive.rs) uses one shared sample per state directory. A client reads due counters before opening the write transaction. Inside the transaction it checks the shared timestamp again. A reading at least 20 ms old at publication is discarded. Only one update advances the shared history. It needs no process scan, shell command or background service. Inactive pages can take time to reclaim.

NativeBuild checks that the new estimate fits the current available memory after the reserve. It also checks the sum of active estimates and the new estimate against the largest available amount observed since the current group began. This preserves claims before a job reaches its peak without subtracting its entire peak again from a later reading. When all holders leave, the next group starts with current headroom.

| Queue reason | When a job waits |
| --- | --- |
| `cpu_budget`, `memory_budget` | Active reservations leave too little of the configured budget. |
| `memory_reserve` | The request would consume reserved host memory or exceed the group's capacity. This applies to light tasks too. |
| `telemetry_unavailable` | A heavy job is active and the host lacks a reliable CPU interval. This includes cold starts, stale samples, counter resets and unsupported platforms. Only one heavy job may run until readings recover. |
| `cpu_pressure` | Two consecutive intervals exceed the CPU budget. One heavy job can still make progress. |
| `memory_pressure`, `swap_growth` | Critical pressure blocks new heavy work immediately. Warning pressure or growing swap must persist for two readings. Setting `memory.pause_on_pressure` to false disables these two signals. The reserve still applies. |
| `recovery` | A paused signal needs at least 300 ms of fresh, settled readings. CPU must fall to 95% of its configured limit or lower. |

A client can collect the first CPU delta after 20 ms. Stable readings can be reused for 250 ms. During pressure or recovery the interval is normally 100 ms. A gap over one second invalidates the previous rate. No timer runs after clients exit. Adaptive run details include `adaptive.millicores`, `adaptive.memory_mib` and the last `adaptive.wait_reason`, which is null for immediate admission.

Set `NATIVEBUILD_MEASURE_RESOURCES=1` separately to collect [process and host diagnostics](measurement-template.md#native-resource-measurements). This flag has no effect on admission. The [adaptive comparison](measurement-template.md#adaptive-scheduling) records the costs of both strategies. Learned estimates and automatic worker selection remain future work.

## 5. Storage, notification and recovery

The first scheduled acquisition upgrades the [private timeline](../src/timeline.rs) from version 2 to 3 in a transaction. The new `scheduler_tasks` table stores one row per request, including the owner key, sequence, hashed project and resource keys, slot requirements, limits, timestamps, state, wait reason and optional run ID. A single status change activates all claims. A partial failure rolls back the transaction. Existing runs stay intact. Future adaptive profiles would require separate storage.

Previewing settings and listing an unused queue leave the schema alone. Disabling the queue does not downgrade the database. Older releases that require version 2 cannot open it. For a reversible trial, use a separate state directory and return to the original one after all trial clients exit.

### Mixed versions

The first scheduled acquisition adds missing columns for priority, monotonic enqueue time, project turn, ordering settings, millicores and estimated MiB to an existing schema 3 queue. A single row in `scheduler_pressure` stores the adaptive reading and recovery state. Static clients leave that row alone. The migration is transactional. The previous static release can still read and insert rows and enforce slot and resource limits. A mixed queue falls back to the previous request-ID ordering while any waiting request lacks ordering metadata. Both versions must agree on who can advance. Fair ordering resumes when those requests leave the queue.

Drain the queue before switching strategies, changing budgets or ordering rules, or upgrading any client. Use adaptive scheduling only with clients that support it. A new request with conflicting ordering settings fails while requests using the earlier settings remain. Recording the policy with the request avoids two clients waiting on different winners.

Older clients may reject a newer timeline schema. However, older [delegated image builds](../src/image/plan.rs) take an exclusive `heavy.lock` without opening the timeline. A schema upgrade alone cannot exclude them. Keep the original lock file in the same state directory across upgrades and rollback. Never unlink or replace it while clients can use it.

Each new heavy owner must also hold a shared lock on that file. Try the lock without blocking before committing the SQLite claims. On contention or a failed admission, release any tentative claims and locks before waiting. Keep the shared lock through conflicting publication and cleanup. SQLite limits concurrency among new owners. An older exclusive owner blocks all new heavy work and vice versa.

This lock covers heavy work only. Older clients cannot enforce new output claims, pause rules or recovery policy. Where safe coexistence is unavailable, drain the queue, stop legacy entry points and upgrade all clients before enabling the new policy. Apply the same precautions to rollback.

### Waiting and recovery

On macOS, blocked clients use `kqueue` notifications and check SQLite's data version before attempting another write. A timeout bounds the wait to 150 ms, or 25 ms when waiting for a legacy lock. Other supported Unix builds use bounded sleeps. The oldest waiting client checks for stale owners roughly every 300 ms. If that waiter dies, another can take over. When queue order is the blocker, a timed check can detect a change in effective priority without another database write. Listing the queue, reading history, stopping work or starting a scheduled job also triggers recovery as needed.

The CLI probes separate owner and inherited worker locks. If a running owner disappears, recovery marks the run failed with `details.interrupted`. A surviving worker or an uncertain process group keeps the request `quarantined` until the probes establish exit. A reused group ID may delay recovery. NativeBuild never kills a process based on a recorded ID alone. No scheduler daemon remains after the clients exit.

A hard kill can leave unused snapshots or lock files behind. Detached services that leave the process group and close inherited descriptors require independent supervision. Recovery does not restart abandoned jobs or tear down external services. The following rules also guide future workflow recovery.

- Attempt admission immediately. On contention, compare a bounded wait with change notifications and a timed recheck. Register interest before checking the queue generation again to avoid missing a release.
- Never hold a SQLite transaction while waiting, performing filesystem traversal, running a command, sampling the system or cleaning up.
- Make cancellation and claim release idempotent. Persist stop requests for queued jobs even before a run ID is available. Link queue IDs to timeline IDs explicitly.
- Use process-owned locks for liveness and record enough identity to distinguish a reused PID. A stale PID alone cannot authorize signaling a process or reclaiming a service.
- A killed CLI may leave a child, database or container running. Reconcile owned resources before reopening conflicting slots. Quarantine uncertain claims and explain the recovery action. Never remove unrelated resources.
- Have existing waiters check owner liveness on bounded timed wakeups even if no notification arrives. After a crash, reconcile stale claims before retrying admission. A waiter must make progress without a third client. If no client remains, recover on the next invocation after a crash or reboot. Do not silently resume an abandoned command. Revalidate all inputs on an explicit retry.
- Keep the ordinary task outcome and cleanup outcome visible. Report an interrupted or incomplete workflow accurately. Never promote it to a passing release check.

## 6. Workflow behavior

Scheduled verification acquires one reservation from admission through cleanup. Its run ID doubles as `details.workflow_id`. The policy preview shows `task.workflow_stages`, and the run records the same ordered list in `details.workflow_stages`. The runner checks the actual stages from the approved snapshot against the reservation before running them. No child waits on the parent's slot or needs an environment variable to bypass admission.

The parent keeps its priority and takes the union of all exclusive resources and the lowest applicable worker cap. Serial workflows use the largest stage estimate as their memory floor. Database integration inherits both `integration` and `test` policies. The adaptive scheduler also respects the parent estimate. A stage can therefore prevent the whole workflow from starting even when a heavy slot is free.

| Workflow | Stages in execution order |
| --- | --- |
| SQLite web | `journey` → `routes` |
| [Trusted workflow v1](workflow-pilot.md) | `migrate` → `ready` → `restart` → `test` → `worker` → `output` → `cleanup` |
| [Trusted application preflight](../README.md#check-a-trusted-app-before-building) | `lint` → `test` alongside `typecheck` when eligible. Otherwise `lint` → `typecheck` → `test`. |
| Application | `lint` → `typecheck` → `test` → `build` |
| Application with database integration | `lint` → `typecheck` → `integration` → `build` |

SQLite route checks run inside `verify`. Configure their requirements on `verify` itself. Only independently supported task names, such as `journey`, accept a separate policy.

`preflight-in-place` inherits `verify` policy and the policies for lint, type checking and tests. Its approved stage list describes coverage. With `task.preflight_overlap` enabled, the scheduler counts two concurrent slots within the machine and repository limits, one heavy slot and one full-check slot. It holds the worktree and compiler claims under one request. The memory estimate combines the type check with the larger of lint and test. Static mode uses slot limits. Adaptive mode keeps serial execution and the ordinary resource checks.

Overlap requires the static scheduler, at least two concurrent slots at both levels and no shared named claim between type checking and either live stage. If the policy allows overlap but the slots are busy, the workflow queues for both. With the scheduler off, the legacy heavy lock covers the serial run. The two-slot reservation is stored with the resource claims. Drain older CLI processes before sharing a queue with this version, since older clients count one slot per request.

The private source copy holds generated declarations and compiler state. Lint and Vitest have separate temporary directories and share the locked live checkout sequentially. Vitest writes its JSON report outside the checkout. The request keeps child process groups under the parent lease, stops running siblings on failure or cancellation and rechecks the approved inputs before replacing saved compiler state. The workflow never publishes a build.

Other verification workflows keep their existing order. A later workflow planner may run independent stages together only when the project contract allows it. One example is preparing an isolated database while lint and unit tests run. Wait for route generation before building if both use the same output directory. Wait for the build, migrated database and required services before live tests.

Preserve error propagation, restart checks, migrations, worker health, test identities, skipped and pending counts, export validation and cleanup. A failed prerequisite must block dependent stages and leave them visibly pending or incomplete.

### Opt-in live test rebalancing

The [CLI example](../README.md#rebalance-live-test-files) uses `scheduler rebalance` to produce a file assignment for a project-owned runner. Planning is independent of queue admission and works with the scheduler disabled. The command cannot increase concurrency, start a process on a worker or authorize execution. The caller supplies the current split after applying its existing capacity limits. Only use ordinary lanes for files that can move between equivalent isolated workers.

Read one version 1 request of at most 1 MiB from stdin. Use JSON objects with named fields. Unknown or repeated fields, malformed timings and invalid plans fail without returning a partial plan. Standard output contains the caller's file IDs on success. Keep the input and result private.

| Field | Contract |
| --- | --- |
| `plan.scenario` | The file on the dedicated worker. It stays there for the entire parallel phase. |
| `plan.lanes` | One to 64 ordered lists of ordinary file IDs, plus the separate scenario worker outside these lists. At least one ordinary file is required. Skip any empty list. |
| `plan.serial` | Files to run alone after all parallel workers finish, in the supplied order. May be empty. |
| `plan.together` | Optional disjoint groups of two or more ordinary files, listed in their existing order on the same lane. Each group moves as one unit. |
| `history` | Optional successful observation of the original split. Supply `success`, `scenario`, `scenario_ms`, `serial` and `lanes`. Each ordinary lane carries `overhead_ms` and `files` as ordered `[id, duration_ms]` pairs. |

Use unique nonempty IDs across scenario, ordinary and serial files. Relative paths work. Avoid absolute paths, empty components, traversal, backslashes, colons, leading dashes in components, surrounding whitespace and control characters. Resolve IDs against the runner's trusted inventory. Never interpolate them into a shell command.

Timings are integer milliseconds. Each file and lane overhead fits an unsigned 32-bit value. Use a positive duration for the scenario. The earlier observation from a [timing replay](measurement-template.md#replay-live-test-timings) can also include `passed`, `started_ms`, `ready_ms`, `serial_ms` and `total_ms`. Omit optional clocks you did not measure. The planner checks the supplied total against measured stages and never uses serial time to favor either split.

The [planner](../src/core/rebalance.rs) sorts whole groups by decreasing duration. Ties preserve declared group order, then the original order of single files. Each group goes to the least loaded ordinary worker including its launch cost. The first worker wins ties. Skipped workers contribute zero time. Both estimates include the concurrent scenario in the maximum. Neither includes the CLI call, setup, serial checks or final teardown.

The response contains `version`, `plan`, `reason`, `before_ms` and `after_ms`. With `faster` the estimated parallel phase is strictly shorter. With `no_gain` the original assignment wins or ties, so both clocks describe the original. With `no_history`, `failed_history` or `history_mismatch` the current plan is returned unchanged with null estimates. A failed result or zero passing assertions cannot train the planner. Changed scenario or serial IDs, lane count, lane membership or file order invalidate history. File names alone cannot prove that the assertions are unchanged. The runner must still verify the actual results.

### Duplicate and superseded requests

- A manual test request executes tests. An ordinary build executes the compiler. Existing explicit artifact reuse keeps its own approval and validation rules.
- Each watcher owns a session and one pending generation. A newer approved snapshot replaces a queued generation in place, keeping its priority, request ID and age. The event's `details.watch` includes `session_id`, `generation`, `superseded_generation` and `superseded_request_id`. The last two are null when no pending input changed. Saves between observations can coalesce. An obsolete active check ends as cancelled with `details.superseded`. An explicit stop takes precedence.
- `build-in-place` uses the heavy build policy and a separate approval. After admission the CLI must acquire the checkout directory lock. A conflict fails the request. This lock coordinates NativeBuild clients across state directories. External tools such as npm and Next dev servers do not participate.
- The approved `build-reuse-compiler` variant keeps the ordinary build limits. Every admitted request produces its own compilation. A busy private compiler slot falls back to the current installation copy.
- Concurrent `build-reuse` clients queue independently. A later client can reuse a finished artifact only after validation, with its own run ID and a reference to the publishing run. No clients share a running compiler. The following conditions apply to any future sharing of active work.
- Permit sharing a build only as an explicit opt-in after validating the exact source, toolchain, dependencies, selected arguments, platform, relevant environment, trust domain and output contract. Keep a separate result and cancellation handle per requester.
- Do not share database or live-test results. Cancelling a subscriber must leave an authorized shared execution running while another subscriber still needs it.

## 7. CLI and future desktop client

These controls apply to clients sharing `NATIVEBUILD_HOME`. Queue JSON and scheduled run events use schema version 1. Add `--json` to the controls, status or doctor for scriptable output. The original cancel, stop and config commands already return JSON.

| Command | Purpose |
| --- | --- |
| `nativebuild queue` | Show request and run IDs, task, status and wait reason |
| `nativebuild queue --json` | Return versioned, machine-readable state with slot flags and elapsed times |
| `nativebuild queue --watch` | Observe changes while the command remains open |
| `nativebuild queue explain REQUEST_ID` | Explain the binding limit or resource conflict |
| `nativebuild queue pause` and `nativebuild queue resume` | Suspend and resume new admissions, preserving running jobs |
| `nativebuild queue priority REQUEST_ID high` | Change the priority of a pending request within policy |
| `nativebuild queue cancel REQUEST_ID` | Cancel a queued request |
| `nativebuild stop RUN_ID` | Retain the existing stop operation for active work |
| `nativebuild scheduler status [PROJECT]` | Show occupied slots, budgets and available capacity |
| `nativebuild scheduler config [PROJECT]` | Preview limits and their sources without executing a task |
| `nativebuild scheduler rebalance` | Plan ordinary live test groups from JSON on stdin without using the queue |
| `nativebuild scheduler doctor [PROJECT]` | Diagnose ownership, locks, configuration and policy conflicts |

The CLI applies `--priority`, `--queue-timeout SECONDS` and `--no-wait` to `run`, project and image `build`, `test`, `verify`, `watch` and `bench`. These options require an enabled scheduler. Priority changes require fair ordering and must respect both the stored and current machine ceiling. A change affects only a queued request and preserves its age. A timeout overrides `scheduler.queue.default_timeout_seconds` per admission, including a late promotion. The deadline bounds admission. After registration, cleanup can still wait up to five seconds for another SQLite writer.

With `--no-wait`, the planner reserves peak claims before preparation. This includes the heavy slot and worktree for a possible broad `fast` fallback. Benchmark repetitions share one grant and still validate each snapshot. A single watch reacquires on each generation. Dual watch rejects `--no-wait` before either job starts. A timeout and `--no-wait` are mutually exclusive.

| Exit code | Scheduling outcome |
| --- | --- |
| 0 | Successful control or completed work |
| 1 | Admission timeout, incompatible policy, missing request or failed doctor checks |
| 2 | Invalid CLI arguments, such as a nonpositive request ID or unknown priority |
| 75 | No-wait admission was busy, including contention for the scheduler database. The CLI writes a reason to stderr and starts no stage for this request. |
| 130 | Waiting cancelled, active job stopped or queue watch interrupted |

Pause and resume update a singleton in the timeline under the same write lock that grants slots. Already admitted jobs keep running. A regular promotion needs a new grant and may wait during a pause. Resume wakes waiters and temporarily identifies suspended requests as `rechecking` until their owners refresh the reason. Drain older clients before relying on these controls. Legacy clients do not check the pause bit.

`queue --watch --json` emits one complete snapshot per line, initially and on observed state changes. It samples every 150 ms and can coalesce brief transitions. Elapsed time alone causes no output. An unused home keeps the original one-shot response with only `schema_version` and `requests`. Watched snapshots also include `paused`. Queue rows include a stable `request_id`, nullable `run_id`, task, status, base priority, wait reason, slot flags, timestamps and durations for the current queue entry. Listing can recover abandoned leases. `explain`, `status` and `doctor` inspect state without recovery. Available slots describe unreserved capacity. Check the pause flag, legacy lock, policy and pressure separately.

Recorded tasks keep the existing running and terminal JSON events on stdout. Progress goes to stderr. Scheduled events add `stage`, using the task name until a more specific stage is known. The fields below are in `details`.

| Field | Meaning |
| --- | --- |
| `request_id`, `priority` | Stable request identity and base priority at the latest grant |
| `wait_reason` | Last observed blocker, or null on immediate admission |
| `queued_ms` | Cumulative monotonic time spent queued, including a cancelled or timed-out broad fallback |
| `queue_ms` | Existing elapsed time obtaining successful grants, including admission overhead and retries |
| `admitted_at_ms` | Latest successful admission as Unix time in milliseconds |
| `requested_workers`, `effective_workers` | Explicit request or null, and workers selected for tasks with a worker setting |

The desktop application should display these events and invoke the same controls. It must not maintain a second queue or make independent admission decisions.

## 8. Implementation checklist

Each ticket is one reviewable change. Capture a baseline from the accepted preceding version before modifying it. Use an isolated worktree or disposable source copy for trials, a private state directory and synthetic fixtures. Compare release binaries with identical inputs. Keep each patch reversible and retain the evidence for the next ticket.

### NB-22 · Baseline and instrumentation

- [x] **Scope.** Start from the current CLI. Inspect `src/core/scheduler.rs`, `src/task.rs`, `src/timeline.rs` and `src/image/plan.rs`. Add a benchmark driver in `tests/measure_scheduler.py` and extend `docs/measurement-template.md`.
- [x] **Build.** Separate admission bookkeeping, intentional queue wait, preparation, task execution, publication, cleanup and total process time. Count child processes, actual starts, completions, errors and remaining resources.
- [x] **Unit check.** Verify timing boundaries and aggregation against a fake clock. Keep zero-duration cases and failed runs visible.
- [x] **CLI check.** Hold the heavy slot in one process. Submit, inspect and cancel a second request. Repeat with a successful handoff. Confirm which work already happens before admission.
- [x] **Performance check.** Record at least 1,000 short requests and 20 independent CLI starts per startup scenario. Compare instrumented and uninstrumented builds. Reject instrumentation that changes the measured workload or adds more than 1% to representative full runs.

### NB-23 · Configurable policy

- [x] **Scope.** After NB-22, edit scheduler configuration, CLI parsing and policy tests. Update the dependency manifest only if a new parser is justified.
- [x] **Build.** Implement validated defaults, machine limits, project reductions, CLI preferences and an explanation of the resolved settings.
- [x] **Unit check.** Cover missing files, bad types, unknown keys, invalid ranges, impossible requests, forbidden escalation and changed configuration.
- [x] **CLI check.** Compare two projects with different restrictions under one machine policy. Confirm that a repository cannot raise a machine limit.
- [x] **Performance check.** Measure no-config and configured startup independently. Require the uncontended admission budget in section 9. Review the configuration contract before enabling it.

### NB-24 · Cross-process reservations

- [x] **Scope.** After NB-23, edit scheduler ownership, resource keys and reservation tests. Coordinate the interface with the timeline owner.
- [x] **Build.** Add separate heavy and full-check limits, worktree exclusion and all-or-nothing resource claims. Retain the single-slot compatibility path.
- [x] **Unit check.** Check the slot counts for every task variant. Exercise conflicting resources in reverse acquisition order. Verify release after early return, failed spawn and cancellation.
- [x] **CLI check.** Confirm default serialization of a build, verification and integration run. Race a legacy delegated image build against a new heavy job in both start orders. Verify mutual exclusion even after a schema upgrade. Submit 100 concurrent requests across independent worktrees, including duplicate output paths and a database restart. Independently sample actual concurrency and assert all configured limits.
- [x] **Performance check.** Compare uncontended acquisition and release-to-admission latency with NB-22. Fail on any leaked claim, deadlock, oversubscription or handoff outside the section 9 limit.

### NB-25 · Persistent queue and lifecycle

- [x] **Scope.** After NB-24, edit `src/timeline.rs`, scheduler queue and recovery code, and migration tests.
- [x] **Build.** Add request registration, wait reasons, stop requests, timeouts, ownership checks and bounded recovery. Compare wake notifications with bounded polling before choosing the wait mechanism.
- [x] **Unit check.** Test empty and populated databases, migration rollback, simultaneous cancellation and grant, missed notifications and PID reuse.
- [x] **CLI check.** Use two shells to observe and cancel queued work. With a waiter already queued, kill an owner with no children. Verify admission within the recovery bound without starting another CLI. Repeat with a surviving child and confirm that uncertain claims remain quarantined.
- [x] **Performance check.** Measure one and ten waiters, queue reads with 100 requests, and idle CPU after the final exit. Require the cancellation, CPU, memory and queue-read limits in section 9.

### NB-26 · Admission before expensive preparation

- [x] **Scope.** After NB-25, edit `src/task.rs`, `src/workspace.rs`, `src/watch.rs`, `src/image/plan.rs` and application integration tests.
- [x] **Build.** Split cheap request planning from snapshot preparation. Validate the real approved inputs after admission. Keep conflicting claims through export and cleanup. Cover late escalation from selected tests to a broad suite.
- [x] **Unit check.** Reject a modified source, changed tool, stale worker identity or incompatible task after waiting. Preserve existing approval checks, including the queued tool replacement regression.
- [x] **CLI check.** Hold all heavy capacity and queue 20 ordinary builds. Verify that pending builds create no full snapshot, dependency copy, database or application worker. Cancel half, edit one source and release the rest.
- [x] **Performance check.** Compare pending disk writes, process-tree RSS and start latency with NB-22. Require zero full copies before admission, the waiter memory budget and no more than 1% uncontended end-to-end regression.

The [NB-24 through NB-26 trial](measurement-template.md#static-scheduler-benchmarks) met the measured median and p95 limits. The confidence interval for the isolated build overhead still reaches above 1%. Keep scheduling opt-in and repeat that comparison during qualification. Use disposable state for the [trial](../README.md#try-the-static-scheduler). The image contention test uses a simulated external worker.

### NB-27 · Fair scheduling and priorities

- [x] **Scope.** After NB-25, edit the pure scheduling policy and ordering tests.
- [x] **Build.** Implement oldest eligible selection, project rotation, bounded priorities, aging and reservation for attainable long-waiting jobs.
- [x] **Unit check.** Reproduce the five-request ordering example. Run deterministic cases with an endless stream of short arrivals and with a job that can never fit.
- [x] **CLI check.** Start competing projects. Confirm that an independent job uses idle capacity, a conflicting writer stays blocked and an aged job receives the next capacity it needs.
- [x] **Performance check.** Compare strict FIFO and fair selection on the same arrival trace. Require zero starvation in bounded fixtures, no priority bypass of hard limits and queue-read p95 within budget.

### NB-28 · Native resource monitoring

- [x] **Scope.** Branch after NB-22. Edit platform sampling code and independent measurement fixtures. Reuse [the existing process-tree sampler](../tests/process_usage.py) as a cross-check.
- [x] **Build.** Measure CPU, resident memory, memory pressure, swap changes and active workers. Distinguish process-tree usage from host pressure. Document any services or VM consumption outside the tree.
- [x] **Unit check.** Cover process exit during a sample, missing counters, counter reset, PID reuse and stale readings.
- [x] **CLI check.** Use a controlled CPU workload and a bounded memory fixture with children. Compare native and independent samples with aligned intervals. Confirm no helper remains after exit.
- [x] **Performance check.** Alternate sampling on and off. Reject more than 1% execution overhead, unexpected idle activity or unaccounted measurement gaps. Document sampling error before using the counters for admission.

### NB-29 · Adaptive admission

- [x] **Scope.** After NB-26, NB-27 and NB-28, edit scheduler resource decisions and policy configuration.
- [x] **Build.** Combine explicit reservations, current pressure, conservative estimates and a recovery interval. Fall back to safe static limits when telemetry is unavailable.
- [x] **Unit check.** Replay low, rising, critical and recovering pressure. Test stable behavior near thresholds and verify that no request gains workers outside its approved range.
- [x] **CLI check.** Run mixed builds and tests with controlled competing load. Confirm the reported reason for each delayed admission and verify eventual recovery.
- [x] **Performance check.** Compare static and adaptive scheduling with the same worker contracts. Keep adaptive mode opt-in unless it meets the promotion criteria in section 9.

The [adaptive trials](measurement-template.md#adaptive-scheduling) verified automatic recovery under CPU load. Neither workload met the promotion rule. The strategy remains opt-in.

### NB-30 · Queue controls and diagnostics

- [x] **Scope.** After NB-25 and NB-27, edit `src/main.rs`, scheduler diagnostics, CLI tests and the English README. Add adaptive reasons when NB-29 is available.
- [x] **Build.** Add the queue and scheduler commands from section 7, stable JSON events and documented exit behavior.
- [x] **Unit check.** Check JSON compatibility, invalid IDs, unknown priorities, timeouts, pause persistence and cancellation of an already finished request.
- [x] **CLI check.** Saturate all slots. From another process, list, explain, reprioritize, cancel, pause and resume. Confirm that a read-only command neither starts work nor consumes a slot. With only the heavy slot occupied, run a `--no-wait` fast check whose related tests would be empty. Verify a busy result and zero test starts. Release the slot and repeat. The fallback must run once under the original permit.
- [x] **Performance check.** Require queue reads and cancellation to stay within section 9 budgets. Review sample human and JSON output before changing existing CLI behavior.

The [queue controls trial](measurement-template.md#queue-controls) met the read and cancellation budgets. Both p95 values increased from NB-29.

### NB-31 · Workflow scheduling and duplicate handling

- [x] **Scope.** After NB-26 and NB-29, update the task planner, watch mode, application runner and workflow tests.
- [x] **Build.** Model prerequisites, parent reservations, cancellation propagation and safe supersession. Keep reuse limited to validated, published builds. Sharing a running build remains conditional on proving equivalent identity and output ownership.
- [x] **Unit and integration checks.** Cover single-slot admission, failed prerequisites, old generations, tool changes and approval mismatches. [Application tests](../tests/app.rs) cancel one waiting reuse request while the owner publishes and a second waiter validates the output. The compiler runs once.
- [x] **CLI check.** [Run one complete SQLite workflow](../tests/workflow_queue.py), compare HTTP identities against direct execution, check failure and stop cleanup, verify ten independent manual tests and accept only the latest snapshot after 100 queued edits.
- [x] **Performance check.** [Compare total time, work counts and first feedback](measurement-template.md#workflow-scheduling). Reject deadlocks, stale output, unapproved sharing, lost checks and more than 1% overhead on an unchanged single workflow.

### NB-32 · Full workflow compatibility and migration

- [x] **Scope.** Add a [generic workflow fixture](../fixtures/workflow/workflow.mjs), [adapter tests](../tests/workflow.rs) and [migration guidance](workflow-pilot.md). Keep project-specific scripts and evidence outside public files.
- [x] **Build.** Run the approved reference workflow under one NativeBuild admission. Preserve migrations, restart behavior, service readiness, isolated groups, worker health, output validation and teardown.
- [x] **Unit and integration checks.** Reject nested scheduler entry, partial failures, lost services, missing tests, stale evidence and unsupported dependency declarations. Check cancellation and cleanup.
- [x] **CLI check.** [Run the disposable pilot](../tests/workflow_pilot.py) with independent ports, databases, file stores and workers. Deny external executables on the static path and rehearse rollback after draining jobs.
- [x] **Performance check.** [Compare direct Node and three NativeBuild modes](measurement-template.md#reference-workflow-comparison) through cleanup, including queue waits, CPU, RAM and output identity. The synthetic pilot has no authority to switch existing projects. Keep default policy qualification open.

### NB-33 · Qualification and default selection

- [x] **Scope.** The [qualification procedure](measurement-template.md#scheduler-qualification) and [benchmark record](benchmarks.md#scheduler-qualification-and-rollback) cover the default policy. Keep raw measurements private.
- [x] **Build.** Record the decision, limits and [rollback steps](measurement-template.md#sustained-use-and-rollback). Check the same release with scheduling disabled, static and adaptive.
- [x] **Unit check.** The default Rust and Python regression suites passed, including scheduler, cancellation, migrations, tool changes, permissions and interrupted publication. Eight opt-in Rust tests were ignored. The live adaptive pressure check is tracked separately.
- [ ] **CLI check.** Repeat the matrix below on a clean installation and an upgraded state directory. Include a sustained mixed workload for at least 60 minutes and verify that resources return to baseline.
- [ ] **Performance check.** Apply every hard budget, explain outliers, report inconclusive comparisons and retain the simplest strategy supported by the evidence. Review the change of defaults separately.

**Decision on 22 December 2026.** Keep the single heavy lock by default. When scheduling is enabled, use static unless the operator selects adaptive. The busy-host trial exceeded the admission and queue-read limits. Adaptive work timed out under memory pressure. Clean and upgraded state passed policy rollback. A change of defaults needs a new complete comparison under the [same limits](#9-performance-qualification). Keep the release checks open.

**Follow-up on 23 December 2026.** The [local build trials](benchmarks.md#static-scheduler-admission-on-local-builds) put median added admission below 1 ms on both fixtures after removing repeated reads. End-to-end results varied across trials. The final paired interval still crossed the 1% limit. A job that timed out after the CPU budget cleared reported `memory_pressure`. Repeat qualification on an idle host with memory safeguards enabled before reconsidering the defaults.

## 9. Performance qualification

The following targets are proposed engineering budgets. Only the baseline and qualification trials can establish actual performance.

| Metric | Target | Qualification limit |
| --- | ---: | ---: |
| Added admission time with capacity available, median | 0.25 ms | 1 ms |
| Added admission time with capacity available, p95 | 1 ms | 3 ms |
| Release to admission of an eligible waiter, p95 | 10 ms | 50 ms |
| Queued cancellation acknowledgment, p95 | 50 ms | 250 ms |
| Incremental memory per waiting request | 2 MiB | 5 MiB |
| Resident scheduler helpers after all clients exit | 0 | 0 |
| Scheduler CPU with no active clients | 0% | 0% |
| Aggregate CPU of ten idle waiters, one core = 100% | Below 0.5% | 2% |
| Reading 100 requests, p95 | 5 ms | 25 ms |
| End-to-end regression on an uncontended full build | Below 0.2% | 1% |
| Interactive time to first useful result, p95 regression against static scheduling | 0% | 5% per scenario |

Measure the memory increase relative to an equivalent idle CLI process and also report total resident memory per waiter. Measure full process startup separately from internal admission. The 1 ms budget concerns additional scheduler work when capacity is available. Waiting for an occupied resource is a separate measurement.

### Experiment matrix

| Scenario | Load | Evidence |
| --- | --- | --- |
| Uncontended scheduling | 1,000 short admissions and at least 20 CLI starts | Scheduling overhead, startup and empty-queue cost |
| Light work during a build | Two clients | First useful result and interactive wait |
| Concurrent builds | Two independent and two conflicting checkouts | Utilization, isolation and total completion time |
| Builds and tests | Mixed unit, database and full verification jobs | CPU, RAM, throughput, approvals and outcomes |
| Project fairness | Five projects and ten clients | Longest wait, order, aged-job progress and project share |
| Queue burst | 100 pending requests | Query latency, wakeups and atomic claim limits |
| Duplicate work | Ten equivalent requests with sharing off and explicitly on | Actual execution count, subscriber cancellation and output identity |
| Watch edits | 100 changes, including same-size edits | Latest approved result and superseded requests |
| Failure recovery | 100 controlled interruptions | Stale claims, orphan processes and recovery delay |
| Resource pressure | Bounded synthetic load and replayed pressure traces | Swap growth, admission reductions and recovery |
| Sustained use | At least 60 minutes | Memory growth, resource leaks, fairness and completion rate |

### How to compare

1. Compare the direct project command with NativeBuild’s single-slot, static and adaptive modes. Identify differences in scope. Use direct npm only for work it actually performs.
2. Keep the same source, dependencies, toolchain, test selection, database starting state, worker limits and hardware. Measure cold, warm and edited cases separately. Include startup, approval inspection where required, waiting, preparation, execution, publication and synchronous cleanup.
3. Alternate runner order. Start with five independent runs per long scenario per variant and collect at least 20 warm samples before presenting distribution estimates. Increase the sample count when variation obscures the proposed gain. A noisy result remains inconclusive.
4. Sample the whole foreground process tree at a documented interval. Report CPU and resident RAM as low, median and peak, including the sample count. Report host pressure, swap, service and VM consumption separately. Flag shared-memory double counting and missed short peaks.
5. Verify the work. Compare test paths, titles, outcomes, skips, pending suites, restart and migration assertions, route maps, rendered responses, public asset hashes and required health checks. Include a known failing edit and verify that failure still stops dependent work.
6. Report request-to-result time, queue wait, admission cost, time to first useful feedback, total elapsed time from first request to last cleanup, jobs per minute and cancellation latency. Do not sum overlapping stages.
7. Save a private decision log with hypothesis, configuration, baseline, candidate, range, delta, observed work, failures, verdict and rationale. Keep project names, local paths, command output, credentials and client measurements out of public documentation.

**Proposed promotion rule.** Keep static scheduling as the default until adaptive scheduling reduces median time to finish a fixed mixed workload by at least 10% beyond observed noise, or reduces peak memory by at least 15% with at most 1% additional completion time. Require no lost work, no extra failures or skips, no starvation, no new sustained swap growth and compliance with the hard budgets.

For each interactive scenario, measure from the request or edit through the first useful result, including queue time. Compare light checks during a build and watch edits separately against matched static runs. Block promotion if either p95 exceeds 105% of its static baseline or the evidence is inconclusive. Fix these provisional thresholds before collecting comparison results.

## 10. Migration, rollback and completion

### Adopting the scheduler

1. Run the existing project command and NativeBuild separately on disposable copies. Compare required checks, outputs, timing and resource use.
2. Drain active jobs before switching. Keep one scheduler per resource scope and preserve project locks and release checks.
3. If checks diverge or resource limits are exceeded, pause new work, drain owned jobs and verify the original command on a disposable copy.

### Boundaries

Keep distributed execution, cloud workers, a permanent daemon, automatic termination of builds under memory pressure, machine-learning predictions and a visual workflow editor outside this phase. Desktop work can consume the CLI events after qualification. No migration of a real project or deployment is authorized by this plan.

A separate [three-Mac experiment](measurement-template.md#compare-independent-jobs-on-three-macs) measures the value of splitting independent disposable jobs across trusted hosts. The Mac starting the command coordinates the run and participates as a worker. Every worker follows the same [runtime cache policy](benchmarks.md#shared-runtime-policy-on-three-macs). The experiment does not change admission, discover peers, move an existing project or establish a shared queue. See the [original results and setup cost](benchmarks.md#independent-workflows-across-three-macs).

The [experimental placement policy](measurement-template.md#choose-where-to-run-independent-jobs) chooses how many independent fixture jobs each Mac receives before a batch starts. It keeps two Node workers per job and never migrates work in progress. This policy runs in the Python experiment. The Rust queue still governs local admission separately. See the [placement measurements](benchmarks.md#adaptive-job-placement-on-three-macs).

The [optional session monitor](measurement-template.md#monitor-capacity-during-a-session) can supply capacity readings to this experiment while jobs run. It has no daemon or persistent host history. Its 500 ms freshness limit applies only to fixture placement. The local Rust queue retains its own measurement and admission rules. See the [timing and idle measurements](benchmarks.md#background-capacity-monitoring).

### Definition of done

- [ ] Each supported workflow makes one admission decision per resource scope.
- [ ] Machine and project settings are explainable and enforceable across participating processes.
- [x] Waiting tasks avoid expensive preparation, stale approvals fail safely and controls remain available during saturation.
- [ ] Simultaneous agents and worktrees cannot exceed hard limits or corrupt shared output.
- [ ] Crash recovery, cancellation, nested workflows and cleanup pass the live scenarios.
- [ ] Full verification preserves all required tests, isolation, external service checks and release conditions.
- [ ] Measured overhead meets the budgets. The selected default has reproducible evidence and a tested rollback path.
- [ ] Public code, examples and documentation are in English. Project-specific results stay private.
