---
name: nativebuild-compose
description: Answer which services a compose.yaml would start, in what order and what blocks them. Start, replace, recover or tear down that local stack.
---

Read nativebuild_compose with action `plan` first. Name `services` to preview part of the stack. Dependencies are included. Report the order, blockers and required approvals. A preview starts nothing.

- **Start.** Submit nativebuild_stack with action `up` and one local layout per service. Name each one-time job in `jobs`. A `blocked` reply lists what to fix.
- **Development services.** For an ordinary Compose file, such as a local database, `nativebuild compose start` pulls the images and runs them. The nativebuild_stack tool cannot do this. Ask the user to run it in their own terminal.
- **Replace one service.** Set `replace` on `up`. Mention downtime and lost temporary data.
- **Tear down.** Submit `down`. It keeps named volumes and clears the records of selected jobs, so a later start can run them again.
- **Interrupted replacement.** Read `container ps`, then submit `recover` with the service. Do this before any other change. Recovery, teardown and volume deletion are three separate decisions.

Services find each other by name, such as `db`. Names arrive just after a program starts, so its first connection may need a retry.

A failed start removes only what it created. It cannot undo a job's changes to data. After `job_outcome_requires_review`, check that data first. Never clear the record just to retry.

Follow the [approval rules](../nativebuild/SKILL.md#approve-checks). Read [the options](references/options.md) when you need an exact flag.
