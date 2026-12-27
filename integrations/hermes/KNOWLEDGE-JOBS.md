# Turn on the Forge knowledge jobs

**Installing these jobs on a real Hermes needs the owner's approval first.** They are off by default.

There are four jobs. The last two work as a pair, so install or remove them together.

| Job | Default time | Uses a model | Creates |
|---|---|---|---|
| `Forge knowledge lint` | daily 06:17 | no | one Kanban repair task on days with findings |
| `Forge knowledge digest` | daily 08:00 | no | nothing |
| `Forge weekly technology radar` | Sunday 07:15 | yes | a report |
| `Forge radar triage` | Sunday 09:15 | no | Kanban research tasks for strong items |

Times use the timezone set in Hermes. The commands below were checked against the Hermes v2026.9.24 source, not on a live host. Run them from the repository, as the user that runs the Hermes gateway.

## 1. Check first

```bash
git status --short && git log -1 --oneline
command -v forge-knowledge
hermes cron status
hermes cron list --all
hermes skills list
hermes tools
```

- The checkout is clean and on the reviewed commit. The jobs run scripts from this folder, so do not move it later.
- `forge-knowledge` is found. The gateway service must find it on its own `PATH` too.
- The scheduler is running.
- `forge-tech-radar` and `forge-knowledge-compiler` are in the skills list. `bootstrap.sh` copies them to the default profile, which owns these jobs. The installer stops if one is missing or differs from this checkout. To install only these two:

  ```bash
  for skill in forge-tech-radar forge-knowledge-compiler; do
    mkdir -p "${HERMES_HOME:-$HOME/.hermes}/skills/$skill"
    cp "integrations/hermes/skills/$skill/SKILL.md" "${HERMES_HOME:-$HOME/.hermes}/skills/$skill/"
  done
  ```

- In `hermes tools`, the `cron` platform has web access only: no terminal, file or Kanban tools. This setting applies to every agent job without its own tool list.

## 2. Remove an old radar job

The installer skips a job whose name already exists, so an old radar job keeps its old prompt. If the list shows one, remove it. This also deletes its saved reports.

```bash
hermes cron remove "Forge weekly technology radar"
```

## 3. Install

```bash
bash integrations/hermes/configure-knowledge-cron.sh
hermes cron list
```

The list must show each of the four jobs once. To use other times, set the variables at the top of the script first. Triage must run after the radar has finished, and within 24 hours of it.

## 4. Do one test run

Run one job at a time, and wait for each to finish before the next. `hermes cron runs` shows the result.

```bash
hermes cron run "Forge knowledge lint"
hermes cron run "Forge knowledge digest"
hermes cron run "Forge weekly technology radar"
hermes cron run "Forge radar triage"
hermes cron runs --limit 10
```

- The radar run uses a model. Triage can create real Kanban tasks.
- The radar report must end with one `forge-radar-items` block, and must not say that a skill was skipped.
- Triage prints the number of items and one key for each. Run it again: `hermes kanban list` must show no second copy of a task.
- If triage fails, it creates nothing and gives the reason.

If any check fails, switch the jobs off.

## 5. Switch off

To stop the jobs for now, pause all four. Use `resume` to start one again.

```bash
for job in "Forge knowledge lint" "Forge knowledge digest" \
  "Forge weekly technology radar" "Forge radar triage"; do
  hermes cron pause "$job"
done
```

To remove them, use `remove` in place of `pause`. Also leave `FORGE_ENABLE_KNOWLEDGE_CRON` unset, or the next `bootstrap.sh` run installs them again. Kanban tasks that already exist stay.
