# Hermes integration

This directory binds current upstream Hermes Agent primitives to Forge without duplicating Hermes' execution graph.

## Contract

- Hermes Kanban owns durable task status, dependencies, comments, assignments, review and completion.
- Hermes profiles are stable organisational lanes defined once in `config/worker-lanes.yaml`.
- Hermes profiles use stable Forge model aliases (`forge/coding`, `forge/review`, etc.).
- The Forge Model Gateway selects an eligible Inference Deployment on every model request and forwards to the exact LiteLLM alias.
- `delegate_task` remains short-lived fork/join reasoning only.
- Forge MCP exposes narrow assurance/governance operations plus **read-only** compiled-wiki search/read/lint.
- Trusted knowledge acquisition, raw mutation, compilation, semantic stale mutation and technology promotion are deliberately not worker MCP tools.
- Routing is implicit through the Model Gateway; workers cannot pick a provider deployment through MCP.
- Worker shell processes do not need `DATABASE_URL`, provider credentials, or the LiteLLM master key.

## Bootstrap

Install Hermes Agent and install this Python package on the same trusted control host, then configure the Forge controller/LiteLLM services. Set a strong `FORGE_GATEWAY_KEY` in the Hermes gateway service environment, start workers through `forge-worker-start` (see "Worker credentials" below), and run:

```bash
./integrations/hermes/bootstrap.sh
hermes gateway restart
hermes kanban init
```

The script is idempotent for profile configuration: it reads `config/worker-lanes.yaml`, creates missing durable lanes, refreshes descriptions/model config, replaces the narrow `forge-assurance` MCP entry, and refreshes all Forge Skills into each durable profile.

It intentionally disables Hermes' own direct model fallback chain. Provider/account failover is a Forge placement concern; allowing Hermes to fall back directly to another configured provider could bypass Forge privacy, cost and quota policy.

## Model path

```text
Hermes profile (stable forge/coding)
  -> Forge /v1/chat/completions
  -> capability = coding
  -> Forge placement policy
  -> forge/deployment/<provider>/<account>/<model>
  -> LiteLLM
  -> provider API
```

A retryable 429/502/503/504 from LiteLLM is recorded against the selected deployment. Forge then performs one fresh placement attempt; it does not mutate the Hermes profile identity.

## MCP path

```text
Hermes model tool call
  -> forge-assurance MCP
     -> Task Capsule / Reality Anchor / Trust Envelope / Decision classification
     -> read-only knowledge_search / knowledge_read_page / knowledge_lint
  -> loopback Forge assurance/governance API or local compiled-wiki reader
```

The MCP process receives `FORGE_INTERNAL_URL` and `FORGE_KNOWLEDGE_ROOT`, which are non-secret local references, and the worker's own `FORGE_ASSURANCE_TOKEN`. It has no task-lifecycle mutation tool, provider-selection tool, acquisition tool, compile tool, candidate-promotion tool, or credential tool. Full network/process privilege separation is completed by the Sandbox Broker/capability gateway in M4.

## Worker credentials

Each worker gets a credential for its own task when it starts (ADR-0011). Hermes starts Kanban workers with the program named in `HERMES_BIN`, so set these in the Hermes gateway service environment:

| Setting | Value |
|---|---|
| `HERMES_BIN` | full path of `forge-worker-start` |
| `FORGE_HERMES_BIN` | full path of the real `hermes` program, if it is not on `PATH` |
| `FORGE_ASSURANCE_ISSUE_FILE` | file that holds the `FORGE_ASSURANCE_ISSUE_KEY` value (default `/etc/forge/assurance-issue.key`, mode 0600) |
| `FORGE_PROJECT_ID` | project for tasks that have no capsule yet; the task's Hermes tenant is used if this is unset |
| `FORGE_ASSURANCE_TTL_MINUTES` | life of a credential: 240 by default, 480 at most |

- If no credential can be obtained, the worker does not start and the reason is in its Kanban log. Hermes counts that as a failed start.
- Each credential carries the Kanban run number. When Hermes gives the task to a new worker, the older credential stops working (ADR-0012). There is no other way to cancel one before it expires.
- A worker that runs for longer than its credential can no longer record; it needs a new start.
- The worker runs as the same user as this program, so it could read the issuing key file. See ADR-0011 for what that means.
- `HERMES_BIN` starting the worker directly was checked in the source of Hermes 0.21.5. Later upstream code starts workers through the assignee's gateway instead, so check this again before upgrading Hermes.

### Order for updating a running system

An updated controller refuses writes without a credential, and does not start while any `FORGE_*_KEY` still has its example value. Update in this order:

1. Run `python -m forge_controller.example_keys .env`. Replace every `FORGE_*_KEY` it names. For the others, see [Example passwords](#example-passwords).
2. Update the automation that writes capsules and evidence, so that it sends a credential. The older controller accepts this.
3. Stop giving out new tasks, and let running workers finish.
4. Back up the database, run `alembic upgrade head`, then update the controller.
5. Update the worker host and set up `forge-worker-start` as described above.
6. Run one test task from start to finish, then give out tasks again.

Do not do step 4 without step 5: workers would start, but could not record their work.

### Example passwords

`LITELLM_MASTER_KEY`, `LITELLM_SALT_KEY` and `POSTGRES_PASSWORD` cause a warning, not a refusal, because stored data can depend on them. The controller warns when it starts, but it does not receive the salt, so only the command in step 1 checks that one.

- **New system:** replace all three before the first start.
- **`POSTGRES_PASSWORD`:** PostgreSQL reads it only when it creates the database. On an existing system, change the password inside PostgreSQL as well, then update both database addresses.
- **`LITELLM_SALT_KEY`:** LiteLLM uses it to encrypt the credentials it stores, so a new value makes the stored ones unreadable. If the database was first used without a salt, leave it unset. Follow LiteLLM's own instructions.
- **`LITELLM_MASTER_KEY`:** every program that calls LiteLLM must change at the same time. If the system runs without a salt, LiteLLM encrypted its stored credentials with this key, so treat it like the salt.

## Knowledge maintenance cron

Hermes cron is used only as a scheduler. It does **not** become another project/workflow graph.

The steps to turn the jobs on, test them and switch them off are in [KNOWLEDGE-JOBS.md](KNOWLEDGE-JOBS.md).

The optional setup is:

```bash
FORGE_ENABLE_KNOWLEDGE_CRON=true ./integrations/hermes/bootstrap.sh
```

or independently:

```bash
./integrations/hermes/configure-knowledge-cron.sh
```

Default jobs:

- `Forge knowledge lint` — daily script-only job. Uses no LLM tokens; actionable findings are queued onto Hermes Kanban with an idempotency key and the `forge-knowledge-compiler` Skill.
- `Forge knowledge digest` — daily script-only health/count digest. Uses no LLM tokens.
- `Forge weekly technology radar` — weekly agent scan using `config/technology-radar-sources.yaml`, `forge-tech-radar`, and `forge-knowledge-compiler`. It reports items but may not create tasks, install, adopt, compile, change policy, or promote technology. A pre-run script, `forge-knowledge radar-queries`, picks the queries for the week (`query_rotation.per_run` in the config), so a longer query list does not make a run longer. The installer does not change a job that already exists: remove an older radar job first, then run the installer again.
- `Forge radar triage` — weekly script-only job, two hours after the radar (`FORGE_RADAR_TRIAGE_SCHEDULE`). `forge-knowledge radar-triage` reads the saved radar report, scores each item, and queues `TEST`-tier items for `research`. The task key comes from the artifact address and the ISO week of the report, so a rerun does not add a second task while the first is open. If the report is missing, failed, older than 24 hours or malformed, it creates nothing and exits with an error.

`FORGE_KNOWLEDGE_DELIVER` defaults to `local`; set it to a configured Hermes delivery target such as Telegram when desired. The cron platform should expose only the web/research toolsets required by the weekly radar. Cron-run sessions cannot create additional cron jobs, matching Forge's runaway-scheduling constraint.

## `WAITING_COMPUTE`

Forge already returns structured `WAITING_COMPUTE` when no policy-compatible inference deployment is usable. The current Hermes custom-provider request path does not expose a supported dynamic Kanban task identifier to Forge, so Forge does **not** mutate Hermes' Kanban database behind its back. Automatic compute block/unblock remains an explicit M3 integration item pending a supported Hermes hook/request-context bridge. Until then, the execution graph remains correctly owned by Hermes rather than duplicated in Forge.

## Upstream compatibility target

The integration was designed against the reviewed August 2026 Hermes Agent generation and MCP Python SDK v2. Before upgrading Hermes or MCP, rerun the compatibility review for profile commands, Kanban tools/statuses, cron behavior, MCP configuration and model/custom-provider behavior.
