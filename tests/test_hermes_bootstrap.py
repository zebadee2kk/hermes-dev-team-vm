from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[1]
KNOWLEDGE_JOB_SKILLS = {"forge-tech-radar", "forge-knowledge-compiler"}


def test_bootstrap_materializes_all_manifest_lanes_without_direct_provider_secrets(tmp_path) -> None:
    manifest = yaml.safe_load((ROOT / "config/worker-lanes.yaml").read_text())
    bin_dir = tmp_path / "bin"
    profile_root = tmp_path / "profiles"
    log_path = tmp_path / "hermes-calls.jsonl"
    bin_dir.mkdir()
    profile_root.mkdir()

    fake_hermes = bin_dir / "hermes"
    fake_hermes.write_text(
        """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
with open(os.environ[\"HERMES_FAKE_LOG\"], \"a\", encoding=\"utf-8\") as handle:
    handle.write(json.dumps(args) + \"\\n\")

profile = None
if len(args) >= 2 and args[0] == \"-p\":
    profile = args[1]
    command = args[2:]
else:
    command = args

if command[:2] == [\"profile\", \"show\"]:
    sys.exit(1)

if command == [\"config\", \"path\"]:
    path = Path(os.environ[\"HERMES_FAKE_PROFILE_ROOT\"]) / (profile or \"base\") / \"config.yaml\"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)
    print(path)

sys.exit(0)
"""
    )
    fake_hermes.chmod(0o755)
    # bootstrap.sh checks the "Hermes host Python" via bare `python`; make that the interpreter
    # running this test so the result does not depend on the machine's PATH.
    # An exec wrapper, not a symlink: a symlinked venv interpreter would lose its venv.
    python_shim = bin_dir / "python"
    python_shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    python_shim.chmod(0o755)

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{bin_dir}:{env['PATH']}",
            "HERMES_FAKE_LOG": str(log_path),
            "HERMES_FAKE_PROFILE_ROOT": str(profile_root),
            "FORGE_BASE_URL": "http://forge.invalid/v1",
            "FORGE_INTERNAL_URL": "http://forge.invalid",
        }
    )
    result = subprocess.run(
        ["bash", str(ROOT / "integrations/hermes/bootstrap.sh")],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr

    calls = [json.loads(line) for line in log_path.read_text().splitlines()]
    lane_names = list(manifest["lanes"])
    create_calls = [call for call in calls if call[:2] == ["profile", "create"]]
    assert [call[2] for call in create_calls] == lane_names

    expected_skills = {
        "forge-task-contract",
        "forge-reality-anchor",
        "forge-knowledge-compiler",
        "forge-tech-radar",
    }

    for lane, config in manifest["lanes"].items():
        assert ["-p", lane, "config", "set", "model.provider", "custom"] in calls
        assert ["-p", lane, "config", "set", "model.default", config["model"]] in calls
        assert [
            "-p",
            lane,
            "config",
            "set",
            "model.base_url",
            "http://forge.invalid/v1",
        ] in calls
        assert [
            "-p",
            lane,
            "config",
            "set",
            "model.api_key",
            "${FORGE_GATEWAY_KEY}",
        ] in calls
        assert ["-p", lane, "config", "set", "fallback_providers", "[]"] in calls

        mcp_calls = [
            call
            for call in calls
            if call[:4] == ["-p", lane, "mcp", "add"] and "forge-assurance" in call
        ]
        assert len(mcp_calls) == 1
        assert "FORGE_INTERNAL_URL=http://forge.invalid" in mcp_calls[0]
        assert f"FORGE_KNOWLEDGE_ROOT={ROOT / 'knowledge'}" in mcp_calls[0]
        # Only the variable name is stored; Hermes fills in each worker's own credential.
        assert "FORGE_ASSURANCE_TOKEN=${FORGE_ASSURANCE_TOKEN}" in mcp_calls[0]
        joined = " ".join(mcp_calls[0])
        assert "DATABASE_URL" not in joined
        assert "GROQ_API_KEY" not in joined
        assert "LITELLM_MASTER_KEY" not in joined
        assert "FORGE_SANDBOX_BROKER_KEY" not in joined

        lane_root = profile_root / lane / "skills"
        assert expected_skills.issubset({path.name for path in lane_root.iterdir()})
        for skill in expected_skills:
            assert (lane_root / skill / "SKILL.md").exists()

    base_skills = profile_root / "base" / "skills"
    assert {path.name for path in base_skills.iterdir()} == KNOWLEDGE_JOB_SKILLS
    for skill in KNOWLEDGE_JOB_SKILLS:
        source = ROOT / "integrations/hermes/skills" / skill / "SKILL.md"
        assert (base_skills / skill / "SKILL.md").read_bytes() == source.read_bytes()
    assert not any(call[:1] == ["cron"] for call in calls)

    kanban = manifest["hermes"]["kanban"]
    assert [
        "config",
        "set",
        "kanban.dispatch_in_gateway",
        str(kanban["dispatch_in_gateway"]).lower(),
    ] in calls
    assert [
        "config",
        "set",
        "kanban.orchestrator_profile",
        kanban["orchestrator_profile"],
    ] in calls
    assert [
        "config",
        "set",
        "kanban.default_assignee",
        kanban["default_assignee"],
    ] in calls
