# ADR-0015: A list of open owner decisions with its own read key

**Status:** Proposed (the owner decides on the deployment)

## Context
Forge had no list of open decisions, so a program that shows them to the owner had to know every id. It also had to hold the control key, which can create decisions and do much more. The reason for asking now and the effects of yes and no were in the response to the program that asked, but not in the record.

## Decision
1. `GET /v1/governance/decisions` lists open L2 and L3 decisions, oldest first. `limit` is 1 to 200 (default 100). `after` is the id of the last decision of the previous page, and `total_open` counts all of them.
2. It accepts only `FORGE_DECISIONS_READ_KEY`, and that key is accepted nowhere else. The key must have at least 32 characters and differ from every other `FORGE_*_KEY`, otherwise the list is closed (503).
3. New records keep `why_now`, `yes_effect`, `no_effect` and `asked_by`. If the same request is sent again with other texts, the first texts stay.
4. The list shows the last answer (`DEFER` or `MORE_INFO`) and its time, but not who gave it.

## Consequences
`asked_by` is the statement of the program that created the decision. Every holder of the control key can write any name there, so a display must not present it as verified. It is optional; older programs leave it empty.

All texts in the list come from programs. A display must show them as plain text. They can be sensitive: the list is not limited to texts that are marked as safe for mobile messages.

Older records have no such texts and show `null`. There is no database migration. An older controller ignores the new fields, but drops them from a record that it changes.

The list cannot record an answer. That needs the credential of ADR-0014.
