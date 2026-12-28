---
name: nativebuild-storage
description: Back up, restore, create or delete persistent container volumes.
---

Use nativebuild_container.

1. Read `volume_inspect` for the owner, format and state.
2. Stop and remove the attached service before a backup or restore. Ask first.
3. Submit `volume_backup`. Report the backup name. It is on the same machine and shares its failure risk.
4. Submit `volume_restore` with that backup, a fresh name and the same `data_format`. The original and the backup stay.
5. Verify the restored rows and migrations before calling the copy usable.

Submit `volume_create` only for a new, empty volume.

Deletion is permanent. Only when the user asks to delete that data, read `volume_rm_plan`, then submit `volume_rm`. A request to clean up, remove a service or stop a stack does not include its data.

Follow the [approval rules](../nativebuild/SKILL.md#approve-checks). Read [the options](references/options.md) when you need an exact flag.
