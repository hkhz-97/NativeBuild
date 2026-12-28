---
name: nativebuild-scheduler
description: Explain why local work waits in the queue, or plan a faster live-test split.
---

- **Why is it waiting?** Read nativebuild_queue, then nativebuild_queue_control with action `explain` and the request ID. Report the blocker. Change nothing.
- **Is the policy healthy?** Use nativebuild_scheduler with `status`, `doctor` or `config`.
- **Can live tests finish sooner?** Use action `rebalance` with the runner's plan and history. It returns an estimate. Only an ordinary file can move. Keep the same worker count. Do not start tests or send code to another machine.

Cancel, priority, pause, resume and nativebuild_stop affect other people. Propose one only when the user asks for it. Cancel your own work through its handle.

A pause affects every project and outlasts this connection. After a stop, confirm in history that the run ended. A stop request alone proves nothing.

Follow the [approval rules](../nativebuild/SKILL.md#approve-checks). Read [the options](references/options.md) when you need an exact flag.
