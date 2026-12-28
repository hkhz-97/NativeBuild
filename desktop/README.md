# NativeBuild desktop preview

A SwiftUI client for macOS 14 or later. The app bundles the Rust CLI and uses the same local state as the CLI launched with the same environment. No server starts at login. The preview does not qualify the desktop release or change the CLI rollout gates.

## Build and open

With Xcode and Rust installed, run these commands from the repository root.

```sh
cargo build --release --locked
cd desktop
./bundle.sh
open ".build/NativeBuild Preview.app"
```

To use an existing release CLI, pass its executable path to the script. The bundle is ad hoc signed for local testing. The project still needs its own tools, including Node. Finder launches may have a different search path from your shell. The app adds the standard Homebrew executable directories.

## Check a project

Use **Open project** (⌘O) to select a trusted folder. The app reads available tasks, the Git branch, recent runs and the machine queue. **Commands** (⌘K) filters tasks and navigation actions. Review the project scripts and source before approving the displayed command. The CLI checks the approval digest again. Refresh with ⌘R after editing the project.

**Output** shows the last local run. **Run history** restores the CLI's recorded statuses after a restart. Expand a run and select **View timeline** to inspect it. Duration bars show relative lengths, not actual start offsets. **Stop run** becomes available when the CLI reports a running ID. A request still waiting for admission may have no run ID.

The app also finds a run that another client started for this project. It reads the history once per second until that run ends, and **Stop run** works for it. The output stays with the client that started it. A run whose controller died appears as failed.

**Services** lists the containers that NativeBuild started for this checkout. Read their logs or stop one after a confirmation. Use the CLI to start, restart or remove a service, because those need a reviewed digest. The app contacts Apple Container only when you open or refresh this view.

**Data** lists the saved volumes, backups, networks and guest limits of this checkout. It also shows the memory in use by the commands that the app started, by each virtual machine and in total. The app contacts Apple Container for this only if a service is active.

**Images** verifies the files and digests of one local OCI image folder. It can also build the project's Dockerfile into a new folder after you approve the plan.

**Services** can stop a service after 10 idle minutes. Turn on **Stop when idle** for that service. A run in this project, an action in the app or a connection to a published port restarts the clock. The app also restarts it when it cannot see the port. Traffic between containers does not count, so leave it off for a database that another container uses. The choice ends when you close the app or open another project.

**Services** also has a Compose section. Enter the options for `up` or `down`, one argument per line, and approve the plan that the CLI returns.

**Storage** shows the space that NativeBuild uses for all projects. You can remove one Next.js compiler cache after a confirmation. The app lists builds and other state, but cannot remove them.

**Scheduler** displays a snapshot across projects. Reopen it to update the snapshot. Pause or resume admissions for all projects, or cancel a waiting request. CPU and memory charts use the CLI's retained process-tree samples after the run ends. Very short runs may have no samples. Detailed logs and charts stay in memory and disappear when switching projects or quitting. The app remembers recent folder paths locally.

## Test

Run these commands from this directory. The opt-in integration test copies the bundled syntax fixture, runs a check and confirms that a source edit invalidates the approval. Use an isolated state directory.

```sh
NATIVEBUILD_HOME="$(mktemp -d)/state" \
DESKTOP_TEST_CLI="$PWD/.build/NativeBuild Preview.app/Contents/Helpers/nativebuild" \
swift test -c release
```

Set `DESKTOP_DEMO_PROJECTS` to one or more disposable projects, separated by colons, to run the main actions on each. Install their dependencies first. The test checks a change, runs the full check, then stops a preview or verification from a reopened window.

Set `DESKTOP_TEST_IMAGE` to a PNG path to save the rendered **Services** view.

Tasks that need additional CLI arguments, and live resource streaming remain outside this preview.

For a five-minute idle probe, leave a completed check visible and run `python3 idle.py PID` with the desktop process ID. Avoid interacting with the app until the probe exits. Record the results in the benchmark history.
