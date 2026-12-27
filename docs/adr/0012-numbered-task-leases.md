# ADR-0012: A newer worker's lease number shuts out the older one

**Status:** Accepted by the owner, 27 December 2026. Not deployed.

## Context
If a worker stalls and a second one takes over the task, both can submit results. Task Capsule revisions stop two different versions of the same revision, but not a late worker that writes the next one.

## Decision
- **The number is the Hermes Kanban run ID.** Hermes gives every claim of a task a new run ID, from a counter that never reuses a value. Kanban stays the only task list, and Hermes needs no change.
- **The number is part of the task credential (ADR-0011).** The program that starts the worker sends it when it asks for the credential. The controller signs it, so a worker cannot change it. Capsules and anchors have no new field.
- **The controller remembers the highest number for each task** and nothing else about the lifecycle. It does not issue, renew or expire leases.

| Request | Result |
|---|---|
| Credential for a higher number | Issued. Every older credential for the task stops working for writes |
| Credential for the same number and the same worker | Issued again, for a restart |
| Credential for the same number and another worker, or for a lower number | Refused (409) |
| Credential without a number, for a task that has one | Refused (409) |
| Capsule or anchor write with the newest number | Accepted |
| Capsule or anchor write with an older number, even an exact repeat | Refused (409) |

The check and the write are one database transaction, so a new claim cannot slip in between them on PostgreSQL. SQLite is for tests only.

## Limits
- **The control key is not checked.** It belongs to the owner's side, not to a worker. Automation that finishes work for a worker must use that worker's credential.
- **Ending a run is not enough.** A stalled worker is shut out when the next worker's credential is issued, not when Hermes ends the old run.
- **Reading is not affected.** An older credential can still read capsules in its project until it expires.
- **The shared changeover key has no number.** It must be off before this protection counts.
- **If the Kanban database is replaced, its counter starts again** and the controller refuses the lower numbers. Work stops rather than mixing. An operator must then remove the old rows from `task_leases`.

## Alternatives
- **The controller issues the numbers:** rejected, because it would become a second place that decides who owns a task.
- **A Redis lock with a time limit:** rejected, because a paused worker can wake after the limit and still write.
