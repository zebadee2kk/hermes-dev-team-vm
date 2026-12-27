# ADR-0011: Controller writes require scoped credentials

**Status:** Proposed (owner decision pending on the assurance-writer scope)

## Context
The controller accepted unauthenticated writes to projects, Task Capsules, Reality Anchors, Inference Deployments and quota observations, and the model gateway accepted any caller when `FORGE_GATEWAY_KEY` was unset. Worker lanes (the Hermes MCP assurance facade, `forge-evidence`) legitimately write capsules and anchors, but are deliberately not given `FORGE_CONTROL_KEY`, because that key also resolves owner decisions (agents must not approve their own escalation).

## Decision
Three bearer credentials, each failing closed (503) when unconfigured:

| Credential | Accepted on |
|---|---|
| `FORGE_GATEWAY_KEY` | `/v1/models`, `/v1/chat/completions` only |
| `FORGE_ASSURANCE_WRITE_KEY` | `POST /v1/capsules`, `POST /v1/anchors` only |
| `FORGE_CONTROL_KEY` | governance, projects, deployments, observations, evidence reads; also capsule/anchor writes |

`/v1/route`, `/v1/quota/classify` and `/v1/decisions/classify` persist nothing and stay open; a structural test requires every other mutating route to authorise.

## Consequences
Worker lanes need `FORGE_ASSURANCE_WRITE_KEY` provisioned before a controller running this code is deployed, or capsule/anchor checkpoints return 401. The writer key does not let a worker forge deployments, routing state or owner decisions; it does let a worker write capsules/anchors for any task (per-task binding is a follow-up). `GET /v1/capsules/{task_id}` remains unauthenticated (follow-up).
