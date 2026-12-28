# Running a workflow under one admission

The [local example](../README.md#verify-a-complete-local-workflow) uses one approved Node program to verify a database-backed application. NativeBuild owns admission, process supervision, snapshot cleanup and evidence validation. The program owns its service lifecycle and assertions. This adapter is for trusted code. It cannot certify that an arbitrary script tells the truth about its tests.

## What the pilot executes

1. The [entry point](../fixtures/workflow/workflow.mjs) creates a private directory for each of two groups. Each gets a separate SQLite database and file store. A migration sets the schema version and inserts a distinct row.
2. Each service binds a free loopback port. A readiness request must return generation one and the expected schema version. The runner closes the listeners and databases, reopens the databases and starts generation two.
3. The [notes](../fixtures/workflow/notes.test.mjs) and [photos](../fixtures/workflow/photos.test.mjs) tests read the persisted rows and files over HTTP. The runner compares the exact test paths, titles and outcomes with the approved list.
4. One [worker thread](../fixtures/workflow/worker.mjs) per group reads the database and file independently. By default, the runner starts one thread at a time. With two workers it can prepare both threads early. The exports still run in order after the tests. Each must produce the expected message, exit cleanly and leave its service ready.
5. The runner checks the exported bytes, stops services and removes transient data. Only then does it write both evidence files in the disposable snapshot.

## Adapter contract

Use the [package manifest](../fixtures/workflow/package.json) as the exact schema. The top-level fields are a nonempty `name`, `private` set to true and `nativebuild.workflow`. Version 1 accepts only `version`, `entry`, `tests` and `output_sha256`. Keep the fixed entry `workflow.mjs`, at least two distinct included JavaScript test paths, unique path and title pairs, printable ASCII titles and a lowercase SHA-256 digest. Unknown fields, dependencies, install steps, script wrappers and existing result or output paths prevent approval.

Review the command, source hash, Node identity and expected report in `tasks.verify` from `inspect`. A changed snapshot or Node identity requires a new approval. The scheduler accounts for the `verify`, `test` and `integration` policies together. The adapter runs one supervised `node workflow.mjs` in the snapshot. Its child environment rejects accidental recursive NativeBuild admission. This guard relies on cooperation and provides no isolation from deliberately untrusted code.

| File in the snapshot | Evidence NativeBuild requires |
| --- | --- |
| `workflow-result.json` | Exactly the reviewed `workflow.expected_result`, including all seven stages in order, the expected passing tests, zero skips and zero pending tests |
| `workflow-output.txt` | Bytes matching the approved digest and the report |

Both files must be fresh regular files with one link, each at most 1 MiB. A failed child fails the run. A successful child with invalid evidence yields `incomplete` and exit 1. An explicit stop yields `cancelled` and exit 130. Only a verified success includes `details.workflow_result`. The timeline preserves the report and digest. The snapshot and its output file are temporary. Keep Linux, CI and release requirements separate.

## Review a worker budget

For a single run, pass `--workers N` to both `inspect` and `verify`. Select 1 to 4 workers. The approval includes the budget in `tasks.verify.workflow.workers`. The scheduler checks the limits on `verify`, `test` and `integration`. A request over the limit fails before the program runs. Scheduled runs record `details.requested_workers` and `details.effective_workers`.

NativeBuild passes the approved number in `NATIVEBUILD_WORKERS`. The program must respect that upper bound. Omitting `--workers` leaves the variable unset. The example uses at most two workers, one for each group. Each waits for the main thread to supply its directory after both tests pass. Each export has its own three-second timeout from dispatch. The loopback client uses `node:http`, requires a complete HTTP 200 response within two seconds and parses the JSON body.

To keep inspection and verification in one process, use [inline review](../README.md#review-and-run-in-one-command). With `--approve -` the CLI writes one compact inspection report to stdout. Reply on stdin with the exact approval digest and a newline. A missing, malformed or different digest stops the request. The CLI then follows the ordinary approval checks and emits the same two run events. An edit between review and execution invalidates the approval. This mode also supports `--repeat`. A request cannot combine workers and repetitions.

On macOS, inline review starts the system SQLite library while preparing the inspection. It opens no timeline and reserves no slot before approval. After a scheduled verification, NativeBuild checks the evidence and discards the snapshot. When all workers have exited it records the result and releases the reservation in one transaction. If a worker may still be alive, NativeBuild keeps the claim until it can confirm exit. A stop recorded before completion still takes precedence.

## Repeat a trusted workflow

Use [the repeat example](../README.md#repeat-the-full-workflow) to check one revision for intermittent failures. Select 2 to 16 runs with `--repeat N` on both `inspect` and `verify`. Review `tasks.verify.workflow.repetitions` and `runner_sha256` alongside the entry point, Node identity and expected evidence. A different count or runner requires a new approval. Omit `--repeat` from both commands to return to single runs.

One request holds the reservation until completion or cancellation. NativeBuild starts [one Node host](../src/node/repeat.mjs) and runs workers one at a time. Each gets a fresh copy of the approved snapshot as its working directory, `HOME` and `TMPDIR`. The Rust parent checks both evidence files after every successful worker exit. A failure or incomplete result stops the sequence. The host exits with the request.

The history entry shows the requested count in `details.workflow_repetitions_requested`. The `details.workflow_repetitions` counter shows how many runs passed validation, including when a later run fails. Only a complete batch records the matching report in `details.workflow_result`.

Use this mode only for programs that support Node worker threads. Workers share the process ID and native process state. A worker cannot call `process.chdir()` or receive process signals like the main thread. NativeBuild stops the host process group on cancellation. Use separate invocations to test process startup or process isolation.

## Try a standalone Node build

On Apple silicon, you can compare the current Node on `PATH` with the official Node v26.12.1 build. The [preparation script](../tools/prepare_workflow_node.py) downloads the macOS arm64 archive once. It checks the archive and executable hashes, verifies the code signature and installs only `bin/node` under `target/workflow-node-v26.12.1`. For offline use, pass `--archive PATH` with the same `.tar.gz` file.

Run this example from the repository root after reviewing the bundled fixture. The subshell limits the `PATH` change to this trial. Selecting a different executable requires a fresh inspection.

```sh
(
  set -eu
  runtime=$(python3 -B tools/prepare_workflow_node.py)
  export PATH="$(dirname "$runtime"):$PATH"
  export NATIVEBUILD_HOME="$(mktemp -d)"
  printf '%s\n' '{"scheduler":{"enabled":true,"max_concurrent":1,"max_heavy":1}}' > "$NATIVEBUILD_HOME/config.json"
  nb="$PWD/target/release/nativebuild"
  plan=$("$nb" inspect fixtures/workflow)
  approval=$(printf '%s' "$plan" | python3 -c 'import json,sys; print(json.load(sys.stdin)["tasks"]["verify"]["approval"])')
  "$nb" verify fixtures/workflow --approve "$approval"
)
```

The [timing comparison](measurement-template.md#direct-node-and-repeated-workflows) also runs the standalone binary directly. This separates the effect of the Node distribution from the cost of NativeBuild.

## Rehearse a switch and rollback

The [pilot driver](../tests/workflow_pilot.py) needs macOS, Node 26 and the NativeBuild release CLI. It runs on disposable copies of the bundled example.

```sh
cargo build --locked --release
python3 -B tests/workflow_pilot.py --binary "$PWD/target/release/nativebuild"
```

The driver runs the workflow directly with Node and checks that a broken edit blocks the export. It then tests NativeBuild with only Node and NativeBuild allowed to execute. It checks failures, cancellation and cleanup, then reruns Node to confirm identical output. The [comparison](measurement-template.md#reference-workflow-comparison) measures direct Node and three NativeBuild modes.

For an approved project, preserve its locks, services and release checks. Compare test identities, outputs, timing and resource use on disposable copies before switching. If checks diverge, drain owned jobs and verify the original command again.
