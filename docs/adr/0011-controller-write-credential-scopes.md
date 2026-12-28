# ADR-0011: Controller writes require scoped credentials

**Status:** Proposed (owner decision pending on the assurance-writer scope)

## Context
The controller accepted unauthenticated writes to projects, Task Capsules, Reality Anchors, Inference Deployments and quota observations, and the model gateway accepted any caller when `FORGE_GATEWAY_KEY` was unset. Worker lanes (the Hermes MCP assurance facade, `forge-evidence`) legitimately write capsules and anchors, but are deliberately not given `FORGE_CONTROL_KEY`, because that key also resolved owner decisions (agents must not approve their own escalation; since ADR-0014 answers need a separate key).

## Decision
Six kinds of bearer credential, each failing closed (503) when unconfigured:

| Credential | Accepted on |
|---|---|
| `FORGE_GATEWAY_KEY` | `/v1/models`, `/v1/chat/completions` only |
| `FORGE_ASSURANCE_ISSUE_KEY` | `POST /v1/assurance/tokens` only |
| Task credential, issued by `POST /v1/assurance/tokens` | `POST /v1/capsules`, `POST /v1/anchors`, for the one project and task it names; reading the latest capsule of tasks in that project |
| `FORGE_OWNER_ACTION_KEY` | recording an owner answer, and reading one decision (ADR-0014) |
| `FORGE_DECISIONS_READ_KEY` | `GET /v1/governance/decisions` only (ADR-0015) |
| `FORGE_CONTROL_KEY` | governance except owner answers and the list of open decisions, projects, deployments, observations, evidence reads, issuing task credentials; also capsule/anchor writes |

`/v1/route`, `/v1/quota/classify` and `/v1/decisions/classify` persist nothing and stay open; a structural test requires every other mutating route to authorise.

## Consequences
The controller signs each task credential with `FORGE_ASSURANCE_SIGNING_KEY`, which workers never hold. It names the project, the task, the worker and an expiry of at most eight hours. Evidence written with it is recorded under that worker's name.

`forge-worker-start` asks for the credential when a worker starts and passes it on as `FORGE_ASSURANCE_TOKEN`. It uses `FORGE_ASSURANCE_ISSUE_KEY`, which can issue task credentials and do nothing else, so it does not need the control key. A lane that is not started this way cannot write capsules or anchors. The shared `FORGE_ASSURANCE_WRITE_KEY` works only while `FORGE_ALLOW_SHARED_ASSURANCE_KEY=true`; it can write for any task, so evidence written that way is not independent.

A credential cannot be withdrawn on its own before it expires. Claiming a newer lease for the task ends every older credential for it (ADR-0012).

`forge-worker-start` becomes the worker process, so the worker runs as the same operating-system user and could read the issuing key file. For workers started this way, the binding stops mistakes, not a worker that sets out to get round it. It becomes a firm boundary when the credential is requested outside the worker's user, container or virtual machine and only the credential is passed in.

`GET /v1/capsules/{task_id}` needs a credential, because a capsule holds the objective, workspace facts and results. A task credential can read every task in its own project, so that a worker can pick up a handoff. Another project's capsule is reported as not found.
