---
name: nativebuild-test
description: Rerun tests during repeated edits with sessions, isolated file selections or watches.
---

Choose one path.

- **One run.** Submit nativebuild_test with the files suggested by nativebuild_affected_tests. A stale, incomplete or empty suggestion means the declared suite. Use nativebuild_run_task for another inspected task, such as a type check.
- **Repeated edits.** Submit nativebuild_session with action `test`. After each edit, send the same options with a fresh request_key. Each run needs a new review.
- **Private copy, same files.** Set `isolated` and name the files in `file`. Keep that selection fixed. It proves only those files.
- **Automatic reruns.** Submit nativebuild_watch once. Use `latest` only when `current` is true. An ended watch needs a new review. nativebuild_events only suggests tests.

Choose threads, native imports, a compile cache or an in-place run only on request. Cancel a finished handle to close its session.

On the CLI, `test-session` reads `inspect`, `run DIGEST` and `quit` on stdin. Its selection cannot change while it is open.

Report the first failing assertion, the files that ran and skipped tests. A selected run leaves the full suite and the production build pending.

Follow the [approval rules](../nativebuild/SKILL.md#approve-checks). Read [the options](references/options.md) when you need an exact flag.
