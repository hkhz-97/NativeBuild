---
name: nativebuild-containers
description: Plan, build or verify a container image, and show what a worker would receive.
---

1. Read nativebuild_image with action `inventory` for the project's container files.
2. Read action `explain`. Show the included files, worker, socket and blockers. This sends nothing.
3. Submit action `build` only when the user asks for an image. Name a new output directory. The review shows what a worker receives.
4. Read action `verify` on the finished layout. Its parent directory must be an authorized root.

The native builder needs no worker. Propose Docker, BuildKit or Apple Container only on request, because each receives project files and can download base images. An inventory digest is not an approval.

Report the manifest digest and platform. Nothing is pushed, and a verified image has not been run. Use [runtime](../nativebuild-runtime/SKILL.md) for that.

Follow the [approval rules](../nativebuild/SKILL.md#approve-checks). Read [the options](references/options.md) when you need an exact flag.
