#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="${FORGE_REPO_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
KNOWLEDGE_ROOT="${FORGE_KNOWLEDGE_ROOT:-$ROOT_DIR/knowledge}"
HERMES_HOME_DIR="${HERMES_HOME:-$HOME/.hermes}"
HERMES_SCRIPT_DIR="$HERMES_HOME_DIR/scripts"
DELIVER="${FORGE_KNOWLEDGE_DELIVER:-local}"
LINT_SCHEDULE="${FORGE_KNOWLEDGE_LINT_SCHEDULE:-17 6 * * *}"
DIGEST_SCHEDULE="${FORGE_KNOWLEDGE_DIGEST_SCHEDULE:-0 8 * * *}"
RADAR_SCHEDULE="${FORGE_TECH_RADAR_SCHEDULE:-15 7 * * 0}"
# Must run after the radar has finished and within 24 hours of it.
TRIAGE_SCHEDULE="${FORGE_RADAR_TRIAGE_SCHEDULE:-15 9 * * 0}"

if ! command -v hermes >/dev/null 2>&1; then
  echo "hermes CLI is required" >&2
  exit 1
fi

# Hermes skips a skill it cannot find and runs the job anyway, so stop before changing anything
# if the base profile lacks a skill or holds a different version of it.
unusable_skills=()
for skill_name in forge-tech-radar forge-knowledge-compiler; do
  if ! cmp -s "$ROOT_DIR/integrations/hermes/skills/$skill_name/SKILL.md" \
    "$HERMES_HOME_DIR/skills/$skill_name/SKILL.md"; then
    unusable_skills+=("$skill_name")
  fi
done
if [[ "${#unusable_skills[@]}" -gt 0 ]]; then
  echo "Skills missing or different from this checkout: ${unusable_skills[*]}" >&2
  echo "Expected in $HERMES_HOME_DIR/skills. Run integrations/hermes/bootstrap.sh to install them, then run this script again. No job was created." >&2
  exit 1
fi

mkdir -p "$HERMES_SCRIPT_DIR"
chmod +x "$ROOT_DIR/integrations/hermes/knowledge-maintenance.sh"
chmod +x "$ROOT_DIR/integrations/hermes/knowledge-digest.sh"
chmod +x "$ROOT_DIR/integrations/hermes/radar-queries.sh"
chmod +x "$ROOT_DIR/integrations/hermes/radar-triage.sh"

materialize_wrapper() {
  local wrapper_name="$1"
  local target_script="$2"
  local wrapper_path="$HERMES_SCRIPT_DIR/$wrapper_name"
  {
    echo '#!/usr/bin/env bash'
    echo 'set -euo pipefail'
    printf 'export HERMES_HOME=%q\n' "$HERMES_HOME_DIR"
    printf 'export FORGE_REPO_ROOT=%q\n' "$ROOT_DIR"
    printf 'export FORGE_KNOWLEDGE_ROOT=%q\n' "$KNOWLEDGE_ROOT"
    printf 'exec bash %q\n' "$target_script"
  } > "$wrapper_path"
  chmod 0700 "$wrapper_path"
}

materialize_wrapper \
  "forge-knowledge-lint.sh" \
  "$ROOT_DIR/integrations/hermes/knowledge-maintenance.sh"
materialize_wrapper \
  "forge-knowledge-digest.sh" \
  "$ROOT_DIR/integrations/hermes/knowledge-digest.sh"
materialize_wrapper \
  "forge-radar-queries.sh" \
  "$ROOT_DIR/integrations/hermes/radar-queries.sh"
materialize_wrapper \
  "forge-radar-triage.sh" \
  "$ROOT_DIR/integrations/hermes/radar-triage.sh"

# Read the existing jobs once. If the cron store cannot be listed, the current state is
# unknown: fail closed rather than (re)create jobs that may already exist.
if ! EXISTING_JOBS="$(hermes cron list)"; then
  echo "hermes cron list failed; refusing to create knowledge cron jobs while their state is unknown" >&2
  exit 1
fi

job_exists() {
  local name="$1"
  grep -F -- "$name" >/dev/null 2>&1 <<<"$EXISTING_JOBS"
}

ensure_script_job() {
  local name="$1"
  local schedule="$2"
  local script_name="$3"
  if job_exists "$name"; then
    echo "Hermes cron already configured: $name"
    return
  fi
  hermes cron create "$schedule" \
    --no-agent \
    --script "$script_name" \
    --deliver "$DELIVER" \
    --name "$name" >/dev/null
  echo "Configured Hermes cron: $name"
}

ensure_agent_job() {
  local name="$1"
  local schedule="$2"
  local prompt="$3"
  local script_name="$4"
  if job_exists "$name"; then
    echo "Hermes cron already configured: $name"
    return
  fi
  hermes cron create "$schedule" "$prompt" \
    --script "$script_name" \
    --skill forge-tech-radar \
    --skill forge-knowledge-compiler \
    --workdir "$ROOT_DIR" \
    --deliver "$DELIVER" \
    --name "$name" >/dev/null
  echo "Configured Hermes cron: $name"
}

ensure_script_job \
  "Forge knowledge lint" \
  "$LINT_SCHEDULE" \
  "forge-knowledge-lint.sh"

ensure_script_job \
  "Forge knowledge digest" \
  "$DIGEST_SCHEDULE" \
  "forge-knowledge-digest.sh"

RADAR_PROMPT="Run the Forge weekly technology radar. Read config/technology-radar-sources.yaml and use the forge-tech-radar rules. Run only the queries listed in the script output above; do not run other entries from weekly_queries. If the script output has no query list or reports an error, run no searches and report that query selection failed. Search only for developments since the previous weekly window. Social posts are discovery pointers only: locate a primary artifact before scoring. Ignore engagement metrics. Do not install, execute, adopt, compile into active knowledge, change policy, or promote anything. Do not create Kanban tasks: a separate script does that from your report. End the report with exactly one fenced code block whose language is forge-radar-items. It holds a JSON list with at most 20 items, or an empty list. Each item has only these fields: name, artifact_url (the https address of the primary artifact), summary, and signals (an object of true or false values named primary_source, concrete_artifact, reproducible, production_evidence, measurable_results, postmortem_or_failure_analysis, independent_corroboration, security_advisory_or_research, rumor_only, marketing_only). Set a signal to true only if the primary artifact supports it. Leave IGNORE-tier items out. Keep the text before the block under 500 words."

ensure_agent_job \
  "Forge weekly technology radar" \
  "$RADAR_SCHEDULE" \
  "$RADAR_PROMPT" \
  "forge-radar-queries.sh"

ensure_script_job \
  "Forge radar triage" \
  "$TRIAGE_SCHEDULE" \
  "forge-radar-triage.sh"

echo "Knowledge cron setup complete. No-agent wrappers were installed under $HERMES_SCRIPT_DIR. Ensure the Hermes cron platform toolset permits only the web/research capabilities needed by the weekly radar; script-only lint/digest/triage jobs use no LLM tokens."
