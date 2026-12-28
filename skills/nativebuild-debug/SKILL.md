---
name: nativebuild-debug
description: Explain an earlier failed or missing check from history.
---

1. Read nativebuild_history for this project. It holds five recent runs. The CLI shows 50.
2. Read your own handle with nativebuild_request if it is still open.
3. Report the recorded task, status and time. History keeps no project output. If the error text is gone, say so. Never reconstruct it.
4. To see the error again, propose the same check. A new run tests the current files, so compare the source hash first.

A `running` row is a snapshot. Its owner may have exited. Submit nativebuild_diagnose for Node, npm and TypeScript versions. It runs those tools and needs a host decision.

A run missing from history proves neither success nor failure.

Follow the [approval rules](../nativebuild/SKILL.md#approve-checks). Read [the options](references/options.md) when you need an exact flag.
