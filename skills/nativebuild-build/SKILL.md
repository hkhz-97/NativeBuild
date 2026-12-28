---
name: nativebuild-build
description: Create a production build of a project. Skip container images.
---

Submit nativebuild_build with the project as `context`. A fresh build is the default.

- Refuse `reuse` when the user asks for a fresh build. It can return an earlier matching output.
- `reuse_compiler` still builds fresh and reuses only private compiler work. Offer it on request.
- `in_place` writes to the live checkout. Use it only on request.

After success, report the artifact, its verification and the task that ran. A build proves neither tests nor lint. Never report an earlier output as a new build.

With a platform and output, the same CLI command builds a Linux image. Use [containers](../nativebuild-containers/SKILL.md) for that.

Follow the [approval rules](../nativebuild/SKILL.md#approve-checks). Read [the options](references/options.md) when you need an exact flag.
