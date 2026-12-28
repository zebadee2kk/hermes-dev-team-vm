# ADR-0014: Owner answers have their own credential

**Status:** Proposed (the owner decides on the deployment)

## Context
`FORGE_CONTROL_KEY` could create a decision and also record the owner's answer to it. Every program that asks the owner something therefore could also have answered. The record did not say who answered, through which channel, or when a `DEFER` or `MORE_INFO` was given. The checks, the change of the record and the audit event were separate steps, so two answers at the same moment could both pass.

## Decision
1. `POST /v1/governance/decisions/{id}/owner-action` accepts only `FORGE_OWNER_ACTION_KEY`. The control key can create and read decisions, no more. The owner key can read one decision by its id and answer it, no more.
2. The owner key must have at least 32 characters and differ from every other `FORGE_*_KEY`. Otherwise the endpoint refuses every answer (503).
3. An answer names its `actor`, its `channel`, an `answer_id` that is unique for one press of a button, and `answers_seen`, the number of answers in the record that the channel read. Forge sets the time. All answers stay in the record and in the audit events.
4. Forge refuses (409) an `answer_id` that is already recorded, an `answers_seen` that is no longer correct, and any answer to a decision that is not open.
5. A decision for a new target can name the open one that it `supersedes`. Forge closes the old one in the same transaction in which it creates the new one. Both must name the same `task_id`, and the new one must have at least the same authority level, so a question for the owner cannot be replaced by one that needs no owner. If the owner was asked by Telegram, the adapter reports there that the question was replaced, and removes its buttons.
6. The check, the change of the record and the audit event are one transaction. It locks the row, and a unique event key allows only one change to follow each state.

`telegram` is the only channel. Another one, for example a web page with its own sign-in, needs a change here and its own credential.

7. Evidence of the type `OWNER_DECISION` needs the control key and must match a final answer that Forge has recorded: `claim_ref` is `forge-decision:<id>`, `passed` is true for YES and false for NO, and project, task, commit (in `blocked_refs`) and `capsule_revision` are those of the question. The capsule revision must still be the newest one of the task. A decision that names no task, commit or capsule revision can be answered, but its answer is no evidence.
8. The owner reads the `mobile_summary` that is stored with the decision. A request to send a message names only the decision and cannot carry a text. An answer counts only while the message shows the stored text. Because a decision never changes its text, the record also shows what the owner answered.
9. A decision id is a plain name: letters, digits, `.`, `_`, `:` and `-`, at most 128 characters. The adapter also refuses a record whose id is not the one that it asked for.

## Every way to change a decision
| Code path | Credential | Effect | Test in `test_owner_answer_authority.py` |
|---|---|---|---|
| `answer_decision` (owner-action endpoint) | owner key | the only one that records an answer or sets `RESOLVED` | `test_each_key_on_each_governance_endpoint`, `test_a_refused_key_changes_nothing`, `test_of_many_answers_at_once_exactly_one_counts` |
| `_supersede` (creation with `supersedes`) | control key | sets `SUPERSEDED`; adds no answer, leaves `owner_action` and `resolved_at` | `test_a_replaced_question_never_looks_answered`, `test_a_question_cannot_be_replaced_by_one_that_needs_no_owner`, `test_only_an_open_question_of_the_same_task_can_be_superseded` |
| `POST /v1/notify` of the Telegram adapter | notification key | sends the stored text of one open decision, once; the answer is still the owner's own press | `test_the_owner_reads_the_text_that_is_stored_with_the_question`, `test_only_the_exact_name_of_a_decision_is_accepted` |
| `create_decision` | control key | new record, always open and without an answer | `test_a_new_target_closes_the_old_question`, `test_a_failed_creation_leaves_no_trace` |
| `POST /v1/anchors` with `OWNER_DECISION` | control key | changes no decision, but could look like an answer | `test_evidence_of_an_owner_decision_must_match_the_recorded_answer`, `test_an_answer_is_no_evidence_after_the_task_changed`, `test_an_answer_that_names_no_target_is_no_evidence`, `test_a_worker_cannot_record_an_owner_decision` |

`test_only_known_functions_change_a_stored_decision` fails when another function starts to write decisions. A program with access to the database itself is outside these checks.

A reader must accept an answer only with `RESOLVED` and YES or NO. `SUPERSEDED` is never an answer, also if the owner had deferred the question before.

## Alternatives
A signed statement for each answer would also work, and the controller could then hold only a public key. It needs key pairs and signing in the adapter. A separate secret closes the same gap with what the service already uses. A signature is the next step if the controller host itself must not be able to create an answer.

## Consequences
Forge trusts the holder of the owner key to have authenticated the owner. `actor` is the statement of that service. Someone who can read the environment of the controller, or the credential files of the Telegram service, can still record an answer.

Programs that send answers with the control key stop working (401). This is intended. A test that simulates the owner needs a test Forge with its own owner key.

The controller, the Telegram adapter and the program that asks must be updated together. A decision without `mobile_summary` can be sent only as a notice without buttons. A caller that still sends its own text is refused (422). A message from an older adapter cannot be answered any more; ask again.

The holder of the notification key can still choose when a question is sent, or register it first as a notice without buttons. The holder of the control key writes the questions, so it must state them truthfully.

An older controller that changes a record also drops `mobile_summary` and `capsule_revision`. Such a question must be asked again under a new id.

Old records stay valid. Their list of answers is empty, also if they have an `owner_action`. There is no database migration. If the older controller is installed again, it reads the new records, but it drops the list of answers from a record that it changes. This version then takes them from the audit events. From this version on, a controller keeps stored fields that it does not know. While an older controller runs, the control key can answer again.
