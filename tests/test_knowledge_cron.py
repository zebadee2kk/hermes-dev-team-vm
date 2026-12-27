from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from forge_controller.knowledge import CandidateSignalInput
from forge_controller.radar_triage import RADAR_JOB_NAME

ROOT = Path(__file__).parents[1]
JOB_SKILLS = ("forge-tech-radar", "forge-knowledge-compiler")


def _install_skills(hermes_home: Path) -> None:
    for skill in JOB_SKILLS:
        target = hermes_home / "skills" / skill
        target.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / "integrations/hermes/skills" / skill / "SKILL.md", target)


def test_configure_knowledge_cron_uses_hermes_script_sandbox_and_safe_radar(tmp_path) -> None:
    bin_dir = tmp_path / "bin"
    hermes_home = tmp_path / "hermes-home"
    log_path = tmp_path / "hermes-calls.jsonl"
    bin_dir.mkdir()
    _install_skills(hermes_home)

    fake_hermes = bin_dir / "hermes"
    fake_hermes.write_text(
        """#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
with open(os.environ["HERMES_FAKE_LOG"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(args) + "\\n")
if args[:2] == ["cron", "list"]:
    print("no jobs")
sys.exit(0)
"""
    )
    fake_hermes.chmod(0o755)

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{bin_dir}:{env['PATH']}",
            "HERMES_FAKE_LOG": str(log_path),
            "HERMES_HOME": str(hermes_home),
            "FORGE_REPO_ROOT": str(ROOT),
            "FORGE_KNOWLEDGE_ROOT": str(ROOT / "knowledge"),
        }
    )
    result = subprocess.run(
        ["bash", str(ROOT / "integrations/hermes/configure-knowledge-cron.sh")],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr

    lint_wrapper = hermes_home / "scripts/forge-knowledge-lint.sh"
    digest_wrapper = hermes_home / "scripts/forge-knowledge-digest.sh"
    assert lint_wrapper.exists()
    assert digest_wrapper.exists()
    assert f"FORGE_REPO_ROOT={ROOT}" in lint_wrapper.read_text()
    assert str(ROOT / "integrations/hermes/knowledge-maintenance.sh") in lint_wrapper.read_text()

    calls = [json.loads(line) for line in log_path.read_text().splitlines()]
    creates = [call for call in calls if call[:2] == ["cron", "create"]]
    assert len(creates) == 4

    lint = next(call for call in creates if "Forge knowledge lint" in call)
    digest = next(call for call in creates if "Forge knowledge digest" in call)
    radar = next(call for call in creates if RADAR_JOB_NAME in call)
    triage = next(call for call in creates if "Forge radar triage" in call)
    for call, script_name in (
        (lint, "forge-knowledge-lint.sh"),
        (digest, "forge-knowledge-digest.sh"),
        (triage, "forge-radar-triage.sh"),
    ):
        assert "--no-agent" in call
        assert ["--script", script_name] == call[call.index("--script") : call.index("--script") + 2]
        assert str(ROOT / "integrations/hermes") not in call[call.index("--script") + 1]

    assert "--no-agent" not in radar
    assert ["--skill", "forge-tech-radar"] == radar[
        radar.index("--skill") : radar.index("--skill") + 2
    ]
    assert [radar[i + 1] for i, arg in enumerate(radar) if arg == "--skill"] == list(JOB_SKILLS)
    assert ["--script", "forge-radar-queries.sh"] == radar[
        radar.index("--script") : radar.index("--script") + 2
    ]
    radar_wrapper = hermes_home / "scripts/forge-radar-queries.sh"
    assert str(ROOT / "integrations/hermes/radar-queries.sh") in radar_wrapper.read_text()
    assert "--workdir" in radar and str(ROOT) in radar
    prompt = radar[3]
    assert "Run only the queries listed in the script output" in prompt
    assert "run no searches" in prompt
    assert "Do not install" in prompt
    assert "promote" in prompt
    assert "Do not create Kanban tasks" in prompt
    assert "forge-radar-items" in prompt
    assert "idempotency" not in prompt
    for signal in CandidateSignalInput.model_fields:
        assert signal in prompt
    triage_wrapper = (hermes_home / "scripts/forge-radar-triage.sh").read_text()
    assert f"HERMES_HOME={hermes_home}" in triage_wrapper


def test_knowledge_maintenance_queues_findings_on_hermes_kanban() -> None:
    script = (ROOT / "integrations/hermes/knowledge-maintenance.sh").read_text()
    assert "forge-knowledge" in script
    assert "hermes kanban create" in script
    assert "--idempotency-key" in script
    assert "--skill forge-knowledge-compiler" in script
    assert "kanban.db" not in script


def test_bootstrap_keeps_knowledge_cron_explicitly_opt_in() -> None:
    script = (ROOT / "integrations/hermes/bootstrap.sh").read_text()
    assert 'FORGE_ENABLE_KNOWLEDGE_CRON:-false' in script
    assert "configure-knowledge-cron.sh" in script
    assert "Knowledge cron remains disabled" in script


def _configure(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(ROOT / "integrations/hermes/configure-knowledge-cron.sh")],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("skill", JOB_SKILLS)
@pytest.mark.parametrize("problem", ["missing", "outdated"])
def test_installer_stops_before_any_change_without_a_usable_skill(tmp_path, skill, problem) -> None:
    hermes_home = tmp_path / "hermes-home"
    _install_skills(hermes_home)
    installed = hermes_home / "skills" / skill / "SKILL.md"
    if problem == "missing":
        installed.unlink()
    else:
        installed.write_text("an older version")
    fake_hermes = tmp_path / "bin/hermes"
    fake_hermes.parent.mkdir()
    fake_hermes.write_text(f'#!/bin/sh\ntouch "{tmp_path}/hermes-was-called"\n')
    fake_hermes.chmod(0o755)

    result = _configure(
        os.environ
        | {
            "PATH": f"{fake_hermes.parent}:{os.environ['PATH']}",
            "HERMES_HOME": str(hermes_home),
            "FORGE_REPO_ROOT": str(ROOT),
        }
    )
    assert result.returncode == 1
    assert f"different from this checkout: {skill}\n" in result.stderr
    assert "bootstrap.sh" in result.stderr
    assert not (tmp_path / "hermes-was-called").exists()
    assert not (hermes_home / "scripts").exists()


def _run_configure_with_stateful_fake(tmp_path, *, list_fails: bool) -> tuple[int, list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    state = tmp_path / "jobs.json"
    fake_hermes = bin_dir / "hermes"
    fake_hermes.write_text(
        """#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
state = os.environ["HERMES_FAKE_STATE"]
jobs = json.load(open(state)) if os.path.exists(state) else []
if args[:2] == ["cron", "list"]:
    if os.environ.get("HERMES_FAKE_LIST_FAILS") == "1":
        print("error: cron store unavailable", file=sys.stderr)
        sys.exit(1)
    print("\\n".join(jobs) or "no jobs")
    sys.exit(0)
if args[:2] == ["cron", "create"]:
    jobs.append(args[args.index("--name") + 1])
    json.dump(jobs, open(state, "w"))
sys.exit(0)
"""
    )
    fake_hermes.chmod(0o755)
    _install_skills(tmp_path / "hermes-home")
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{bin_dir}:{env['PATH']}",
            "HERMES_FAKE_STATE": str(state),
            "HERMES_FAKE_LIST_FAILS": "1" if list_fails else "0",
            "HERMES_HOME": str(tmp_path / "hermes-home"),
            "FORGE_REPO_ROOT": str(ROOT),
            "FORGE_KNOWLEDGE_ROOT": str(ROOT / "knowledge"),
        }
    )
    result = _configure(env)
    jobs = json.loads(state.read_text()) if state.exists() else []
    return result.returncode, jobs


def test_configure_knowledge_cron_rerun_does_not_duplicate_jobs(tmp_path) -> None:
    first, _ = _run_configure_with_stateful_fake(tmp_path, list_fails=False)
    second, jobs = _run_configure_with_stateful_fake(tmp_path, list_fails=False)
    assert (first, second) == (0, 0)
    assert len(jobs) == 4 and len(set(jobs)) == 4


def test_configure_knowledge_cron_fails_closed_when_cron_list_fails(tmp_path) -> None:
    first, _ = _run_configure_with_stateful_fake(tmp_path, list_fails=False)
    assert first == 0
    second, jobs = _run_configure_with_stateful_fake(tmp_path, list_fails=True)
    assert second != 0
    assert len(jobs) == 4, "an unreadable cron store must never lead to re-creating jobs"
