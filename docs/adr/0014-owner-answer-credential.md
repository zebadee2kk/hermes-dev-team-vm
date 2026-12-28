# ADR-0014: Owner answers have their own credential

**Status:** Proposed (the owner decides on the deployment)

## Context
`FORGE_CONTROL_KEY` could create a decision and also record the owner's answer to it. Every program that asks the owner something therefore could also have answered. The record did not say who answered, through which channel, or when a `DEFER` or `MORE_INFO` was given. The checks, the change of the record and the audit event were separate steps, so two answers at the same moment could both pass.

## Decision
1. `POST /v1/governance/decisions/{id}/owner-action` accepts only `FORGE_OWNER_ACTION_KEY`. The control key can create and read decisions, no more. The owner key can read one decision by its id and answer it, no more.
2. The owner key must have at least 32 characters and differ from every other `FORGE_*_KEY`. Otherwise the endpoint refuses every answer (503).
3. An answer names its `actor`, its `channel`, an `answer_id` that is unique for one press of a button, and `answers_seen`, the number of answers in the record that the channel read. Forge sets the time. All answers stay in the record and in the audit events.
4. Forge refuses (409) an `answer_id` that is already recorded, an `answers_seen` that is no longer correct, and any answer to a decision that is not open.
5. A decision for a new target can name the open one that it `supersedes`. Forge closes the old one in the same transaction in which it creates the new one.
6. The check, the change of the record and the audit event are one transaction. It locks the row, and a unique event key allows only one change to follow each state.

`telegram` is the only channel. Another one, for example a web page with its own sign-in, needs a change here and its own credential.

## Alternatives
A signed statement for each answer would also work, and the controller could then hold only a public key. It needs key pairs and signing in the adapter. A separate secret closes the same gap with what the service already uses. A signature is the next step if the controller host itself must not be able to create an answer.

## Consequences
Forge trusts the holder of the owner key to have authenticated the owner. `actor` is the statement of that service. Someone who can read the environment of the controller, or the credential files of the Telegram service, can still record an answer.

Programs that send answers with the control key stop working (401). This is intended. A test that simulates the owner needs a test Forge with its own owner key.

Old records stay valid. Their list of answers is empty, also if they have an `owner_action`. There is no database migration. If the older controller is installed again, it reads the new records, but it drops the list of answers from a record that it changes. The audit events keep them.
