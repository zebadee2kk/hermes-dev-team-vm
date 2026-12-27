"""Pick the technology-radar queries for one week, so the weekly run stays bounded."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import yaml


class RadarPolicyError(ValueError):
    """The radar source policy cannot be used to select queries."""


def select_queries(policy: Any, today: date) -> list[str]:
    """Return this week's queries.

    Weeks run Monday to Sunday and are counted continuously, so the rotation does not
    jump at a year boundary. Every query is selected before any query repeats within a cycle.
    """
    if not isinstance(policy, dict):
        raise RadarPolicyError("radar source policy must be a mapping")
    queries = policy.get("weekly_queries")
    if (
        not isinstance(queries, list)
        or not queries
        or not all(isinstance(query, str) and query.strip() for query in queries)
    ):
        raise RadarPolicyError("weekly_queries must be a non-empty list of text")
    if len(set(queries)) != len(queries):
        raise RadarPolicyError("weekly_queries must not contain duplicates")
    rotation = policy.get("query_rotation")
    per_run = rotation.get("per_run") if isinstance(rotation, dict) else None
    if type(per_run) is not int or per_run < 1:
        raise RadarPolicyError("query_rotation.per_run must be a whole number of at least 1")

    count = min(per_run, len(queries))
    week = (today.toordinal() - 1) // 7
    start = week * count % len(queries)
    return [queries[(start + offset) % len(queries)] for offset in range(count)]


def load_queries(path: str | Path, today: date) -> list[str]:
    try:
        policy = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise RadarPolicyError(f"cannot read radar source policy: {exc}") from exc
    return select_queries(policy, today)
