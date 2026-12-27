#!/usr/bin/env bash
# Pre-run script of the weekly radar job. Hermes adds this output to the agent prompt.
set -euo pipefail

ROOT_DIR="${FORGE_REPO_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"

exec forge-knowledge radar-queries --policy "$ROOT_DIR/config/technology-radar-sources.yaml"
