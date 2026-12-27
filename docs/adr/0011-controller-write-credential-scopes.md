# ADR-0011: Controller writes require scoped credentials

**Status:** Proposed (owner decision pending on the assurance-writer scope)

## Context
The controller accepted unauthenticated writes to projects, Task Capsules, Reality Anchors, Inference Deployments and quota observations, and the model gateway accepted any caller when `FORGE_GATEWAY_KEY` was unset. Worker lanes (the Hermes MCP assurance facade, `forge-evidence`) legitimately write capsules and anchors, but are deliberately not given `FORGE_CONTROL_KEY`, because that key also resolves owner decisions (agents must not approve their own escalation).

## Decision
Three kinds of bearer credential, each failing closed (503) when unconfigured:

| Credential | Accepted on |
|---|---|
| `FORGE_GATEWAY_KEY` | `/v1/models`, `/v1/chat/completions` only |
| Task credential, issued by `POST /v1/assurance/tokens` | `POST /v1/capsules`, `POST /v1/anchors`, for the one project and task it names |
| `FORGE_CONTROL_KEY` | governance, projects, deployments, observations, evidence reads, issuing task credentials; also capsule/anchor writes |

`/v1/route`, `/v1/quota/classify` and `/v1/decisions/classify` persist nothing and stay open; a structural test requires every other mutating route to authorise.

## Consequences
The controller signs each task credential with `FORGE_ASSURANCE_SIGNING_KEY`, which workers never hold. It names the project, the task, the worker and an expiry of at most eight hours. Evidence written with it is recorded under that worker's name.

The trusted component that starts a worker must ask for its credential and pass it on as `FORGE_ASSURANCE_TOKEN`. Until that exists for a lane, the lane's capsule and anchor writes are refused. The shared `FORGE_ASSURANCE_WRITE_KEY` works only while `FORGE_ALLOW_SHARED_ASSURANCE_KEY=true`; it can write for any task, so evidence written that way is not independent.

A credential cannot be withdrawn before it expires, and more than one can be valid for a task. `GET /v1/capsules/{task_id}` remains unauthenticated (follow-up).
