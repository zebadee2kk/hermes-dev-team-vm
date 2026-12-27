# ADR-0013: Signed-in workers run in their own disposable virtual machine

**Status:** Direction accepted by the owner, 27 December 2026. The detail below is a draft for review. Nothing is built or switched on.

## Context
Some worker tools use a subscription sign-in that is stored on the machine where they run, and they need to reach their provider over the network. A normal Forge Hand (ADR-005) holds no sign-in and has no network. Adding both to the container would remove its main protection.

A separate Git worktree does not help: it is a folder, not a security boundary.

## Decision
- **A worker that uses a signed-in tool runs in its own virtual machine**, made for one task attempt and destroyed afterwards.
- **Work that needs no sign-in stays in Forge containers.**
- **There is no fallback.** If no virtual machine is available, the task waits. It never moves to a container, a shared machine or the host.
- **Hermes Kanban still decides who does what.** The program that makes the machines is told which task to run. It does not choose tasks or keep a list of its own.

This uses the external disposable VM driver that ADR-010 already allows, with one exception to its rules: the tool's own sign-in is allowed inside the machine.

## What the machine gets

| Item | Rule |
|---|---|
| Base image | Fixed by digest. Holds the tool but no sign-in, key or project data |
| Operating-system user | One unprivileged user, with no administrator rights |
| Sign-in | One, for the tool this task uses. Added at start, never part of the image. Made for workers, not a person's everyday sign-in |
| Repository | A copy at the exact commit. No write access to GitHub |
| Forge credential | Only `FORGE_ASSURANCE_TOKEN` for this task and lease (ADR-0011, ADR-0012) |
| Host access | No shared folders, clipboard, host sockets or virtual-machine controls |
| Limits | Fixed processor, memory, disk and time |

**The Forge credential is requested outside the machine.** The issuing key, control key and signing key never enter it. This gives the firm boundary that ADR-0011 says the current start-up program cannot give.

## Network
- Everything outgoing is blocked unless it is on the approved list for that tool.
- The filter runs outside the machine, so the worker cannot change it.
- Private networks, other workers, the virtual-machine host and cloud metadata addresses are always blocked. The one exception is a single Forge address for capsules and evidence.
- Name lookups go only through the approved resolver, so they cannot be used to send data out.
- An approved address is not proof of safe use (ADR-006). Pushing code and opening pull requests stays with the GitHub broker, outside the machine.

## Life of a machine
1. Hermes gives the task to a worker, which creates a new run number.
2. The trusted starter requests the task credential for that number.
3. It makes a new machine from the fixed image, applies the network filter, then adds the sign-in, credential and repository copy.
4. The worker runs. Its results leave only as a Git bundle, a structured result, and capsule and evidence writes.
5. The starter stops the machine and deletes its disk on success, failure, cancellation or time-out.
6. A clean-up check finds and removes machines with no current task.

If a newer worker takes over, Forge refuses the old worker's results at once (ADR-0012). The old machine must still be destroyed, because it holds a sign-in.

## Review
The reviewer runs in a different machine with a different sign-in. It checks the exact commit and produces its own evidence. A worker cannot start its own reviewer.

## What this does not solve
- **The worker can read its own sign-in.** The machine limits what else it can reach. It does not stop a hostile worker misusing that sign-in at the approved provider until it is revoked there.
- **The provider sees the task's content.** Only work that is allowed to go to that provider may run this way.
- **Destroying the machine does not revoke the sign-in.** Some tools also renew a sign-in while they run, which can end other copies of it.
- **A flaw in the virtual-machine software** could break the boundary.

## Before any worker is used
1. Every test in [Signed-in worker VM tests](../29-signed-in-worker-vm-tests.md) passes on a real, non-production test host.
2. The results are recorded as Reality Anchors with the image digest and host versions.
3. The owner approves switching it on. Passing the tests does not switch anything on.

## Open questions for the owner
1. **Which host runs the test?** Creating the machines needs an approved non-production host.
2. **Do the tools' terms allow a separate worker sign-in?** This must be checked for each tool before a sign-in is made.
3. **How many workers may use one sign-in at a time?** Recommended: one, until renewal has been tested.

## Alternatives
- **Put the sign-in in a Forge container:** rejected. It would need a sign-in and network access in a boundary designed to have neither.
- **A separate user on a shared machine:** rejected. The machine, its network and leftover files would be shared between tasks.
- **One long-lived worker machine:** rejected. Data and any compromise would carry over to the next task.
- **Keep the sign-in outside, behind a gateway that adds it:** better where a tool supports it, because the worker would never hold the sign-in. Review this for each tool. It would replace the sign-in row above.
