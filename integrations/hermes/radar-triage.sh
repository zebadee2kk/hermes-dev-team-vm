#!/usr/bin/env bash
# No-agent job: queue Kanban triage tasks from the latest weekly radar report.
set -euo pipefail

exec forge-knowledge radar-triage --reports "${HERMES_HOME:-$HOME/.hermes}/cron/output"
