from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from forge_controller.radar_triage import (
    RADAR_JOB_NAME,
    RadarItem,
    RadarTriageError,
    canonical_url,
    queue_tasks,
    task_key,
)

ROOT = Path(__file__).parents[1]
SUNDAY = datetime(2026, 12, 27, 7, 30, tzinfo=UTC)
NOW = SUNDAY + timedelta(hours=2)
STRONG = {
    "primary_source": True,
    "concrete_artifact": True,
    "reproducible": True,
    "production_evidence": True,
}


def _item(url: str = "https://github.com/acme/tool", **changes) -> dict:
    return {"name": "Tool", "artifact_url": url, "summary": "A tool.", "signals": STRONG} | changes


def _block(items: object) -> str:
    return f"```forge-radar-items\n{json.dumps(items)}\n```\n"


def _report(tmp_path, response: str, *, title=RADAR_JOB_NAME, at=SUNDAY, job="job1") -> Path:
    folder = tmp_path / "output" / job
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{at:%Y-%m-%d_%H-%M-%S}.md"
    prompt = _block([_item("https://example.com/from-the-prompt")])
    path.write_text(f"# Cron Job: {title}\n\n## Prompt\n\n{prompt}\n\n## Response\n\n{response}\n")
    os.utime(path, (at.timestamp(), at.timestamp()))
    return tmp_path / "output"


def _queue(reports: Path, now: datetime = NOW) -> tuple[list[str], list[list[str]]]:
    commands: list[list[str]] = []
    return queue_tasks(reports, now, commands.append), commands


def _option(command: list[str], name: str) -> str:
    return command[command.index(name) + 1]


def test_only_qualifying_items_become_tasks(tmp_path) -> None:
    items = [
        _item(),
        _item("https://example.com/watch", signals={"primary_source": True, "concrete_artifact": True}),
        _item("https://example.com/second-hand", signals=STRONG | {
            "primary_source": False, "measurable_results": True, "independent_corroboration": True,
        }),
    ]  # fmt: skip
    keys, commands = _queue(_report(tmp_path, "Report.\n\n" + _block(items)))
    assert len(keys) == len(commands) == 1
    command = commands[0]
    assert command[:3] == ["hermes", "kanban", "create"]
    assert _option(command, "--idempotency-key") == keys[0]
    assert keys[0].startswith("forge-radar:2026-W52:")
    assert _option(command, "--assignee") == "research"
    assert "Trust Envelope" in _option(command, "--body")


def test_rerun_and_rewording_give_the_same_key(tmp_path) -> None:
    first, _ = _queue(_report(tmp_path, _block([_item()])))
    reworded = _item("https://www.GitHub.com/Acme/Tool/?utm_source=x#readme", name="The Tool")
    reports = _report(tmp_path, _block([reworded, _item()]), at=SUNDAY + timedelta(hours=1))
    assert _queue(reports)[0] == first


def test_key_changes_with_artifact_and_week_only() -> None:
    item = RadarItem.model_validate(_item())
    other = RadarItem.model_validate(_item("https://github.com/acme/other"))
    assert task_key(item, SUNDAY) == task_key(item, SUNDAY - timedelta(days=6))
    assert task_key(item, SUNDAY) != task_key(item, SUNDAY + timedelta(days=1))
    assert task_key(item, SUNDAY) != task_key(other, SUNDAY)
    # ISO week 53 of 2026 runs over the new year.
    assert ":2026-W53:" not in task_key(item, SUNDAY)
    assert "forge-radar:2026-W53:" in task_key(item, datetime(2027, 1, 3, tzinfo=UTC))


def test_urls_that_name_different_artifacts_stay_different() -> None:
    assert canonical_url("https://e.org/forum?id=a") != canonical_url("https://e.org/forum?id=b")
    assert canonical_url("https://e.org/A") != canonical_url("https://e.org/a")


def test_empty_list_creates_nothing(tmp_path) -> None:
    assert _queue(_report(tmp_path, _block([]))) == ([], [])


@pytest.mark.parametrize(
    "response",
    [
        "No block.",
        _block([_item()]) * 2,
        "```forge-radar-items\nnot json\n```\n",
        _block(_item()),
        _block([_item(), _item("http://example.com/x")]),
        _block([_item("https://user:secret@example.com/x")]),
        _block([_item(idempotency_key="chosen-by-the-model")]),
        _block([_item(name="two\nlines")]),
        _block([_item(signals={"primary_source": "yes"})]),
        _block([_item(signals={"unknown_signal": True})]),
        _block([_item(f"https://example.com/{n}") for n in range(21)]),
    ],
)
def test_unusable_report_creates_nothing(tmp_path, response: str) -> None:
    commands: list[list[str]] = []
    with pytest.raises(RadarTriageError):
        queue_tasks(_report(tmp_path, response), NOW, commands.append)
    assert commands == []


def test_missing_old_or_failed_report_is_an_error(tmp_path) -> None:
    with pytest.raises(RadarTriageError, match="no radar report"):
        _queue(tmp_path / "absent")
    reports = _report(tmp_path, _block([_item()]), title="Another job")
    with pytest.raises(RadarTriageError, match="no radar report"):
        _queue(reports)
    _report(tmp_path, _block([_item()]))
    with pytest.raises(RadarTriageError, match="too old"):
        _queue(reports, SUNDAY + timedelta(days=2))
    _report(tmp_path, "x", title=f"{RADAR_JOB_NAME} (FAILED)", at=SUNDAY + timedelta(hours=1))
    with pytest.raises(RadarTriageError, match="run failed"):
        _queue(reports)


@pytest.mark.parametrize("hermes_exit, expected", [(0, 0), (1, 2)])
def test_script_queues_through_the_hermes_cli(tmp_path, hermes_exit: int, expected: int) -> None:
    _report(tmp_path / "home/cron", _block([_item()]), at=datetime.now(UTC))
    fake = tmp_path / "bin/hermes"
    fake.parent.mkdir()
    fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> "{tmp_path}/calls"\nexit {hermes_exit}\n')
    fake.chmod(0o755)
    # forge-knowledge is installed next to the Python that runs the tests, on PATH or not.
    path = os.pathsep.join([str(fake.parent), str(Path(sys.executable).parent), os.environ["PATH"]])
    env = os.environ | {"PATH": path, "HERMES_HOME": str(tmp_path / "home")}
    result = subprocess.run(
        ["bash", str(ROOT / "integrations/hermes/radar-triage.sh")],
        env=env, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert result.returncode == expected, result.stderr
    assert "forge-radar:" in (tmp_path / "calls").read_text()
    assert ("radar triage failed" in result.stderr) == bool(hermes_exit)
