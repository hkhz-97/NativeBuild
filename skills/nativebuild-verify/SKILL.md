---
name: nativebuild-verify
description: Check whether a project is ready to merge or release.
---

Submit nativebuild_verify. It runs the complete workflow that the project declares, which can include lint, types, tests and a production build.

- For repeated verification, submit nativebuild_session with action `preflight` or `verify`. A preflight leaves the production build pending.
- Use a repeat count, threads or an in-place run only on request.

Read the inspected plan before calling anything ready. List every required check as passed, failed or missing. Name absent database, Linux, browser and CI evidence. A skipped check is missing. A local pass cannot replace hosted CI or a release decision.

Follow the [approval rules](../nativebuild/SKILL.md#approve-checks). Read [the options](references/options.md) when you need an exact flag.
