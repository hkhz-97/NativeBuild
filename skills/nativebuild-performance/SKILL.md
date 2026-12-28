---
name: nativebuild-performance
description: Benchmark repeated syntax or type checks.
---

1. Read nativebuild_inspect and choose a task marked `benchmarkable`. Tests and builds are not eligible.
2. Submit nativebuild_bench with that task and the requested `runs`. Show the review with its repetition count.
3. Report the number of runs, median, p95 and timing scope. Keep batch wall time separate from the individual timings.

An `incomplete` batch has no usable timings. Report the failure. Compare only equal work on the same machine, and state other load. Never call a difference an improvement if it is smaller than the variation between runs.

Follow the [approval rules](../nativebuild/SKILL.md#approve-checks). Read [the options](references/options.md) when you need an exact flag.
