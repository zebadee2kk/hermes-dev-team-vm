from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest
import yaml

from forge_controller.knowledge_cli import main
from forge_controller.radar_rotation import RadarPolicyError, select_queries

POLICY_PATH = Path(__file__).parents[1] / "config/technology-radar-sources.yaml"
MONDAY = date(2026, 12, 21)


def _policy(count: int, per_run: object = 5) -> dict:
    return {
        "weekly_queries": [f"q{i}" for i in range(count)],
        "query_rotation": {"per_run": per_run},
    }


def test_repository_policy_is_bounded_and_covers_every_query() -> None:
    policy = yaml.safe_load(POLICY_PATH.read_text(encoding="utf-8"))
    queries = policy["weekly_queries"]
    per_run = policy["query_rotation"]["per_run"]
    assert per_run == 5
    weeks = -(-len(queries) // per_run)
    for first_week in range(60):  # any starting week, across the year boundary
        seen = set()
        for week in range(first_week, first_week + weeks):
            selected = select_queries(policy, MONDAY + timedelta(weeks=week))
            assert len(selected) == len(set(selected)) == per_run
            seen.update(selected)
        assert seen == set(queries)


def test_selection_is_stable_within_a_week_and_changes_the_next() -> None:
    policy = _policy(14)
    week = {tuple(select_queries(policy, MONDAY + timedelta(days=day))) for day in range(7)}
    assert len(week) == 1
    assert tuple(select_queries(policy, MONDAY + timedelta(days=7))) not in week


def test_short_list_is_not_repeated_within_a_run() -> None:
    assert sorted(select_queries(_policy(3), MONDAY)) == ["q0", "q1", "q2"]


@pytest.mark.parametrize(
    "policy",
    [
        None,
        {},
        {"weekly_queries": ["q"]},
        {"weekly_queries": [], "query_rotation": {"per_run": 5}},
        {"weekly_queries": ["q", "q"], "query_rotation": {"per_run": 5}},
        {"weekly_queries": ["q", 1], "query_rotation": {"per_run": 5}},
        _policy(3, 0),
        _policy(3, True),
        _policy(3, "5"),
    ],
)
def test_unusable_policy_is_rejected(policy: object) -> None:
    with pytest.raises(RadarPolicyError):
        select_queries(policy, MONDAY)


def test_cli_prints_only_the_selected_queries(capsys) -> None:
    assert main(["radar-queries", "--policy", str(POLICY_PATH)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "Selected radar queries for this week:"
    assert len(lines) == 6


def test_cli_fails_without_queries_when_the_policy_is_missing(tmp_path, capsys) -> None:
    assert main(["radar-queries", "--policy", str(tmp_path / "missing.yaml")]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "query selection failed" in captured.err
