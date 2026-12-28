"""Refuse the key values that this public repository gives as examples."""

from __future__ import annotations

from collections.abc import Mapping

_EXAMPLE_PREFIXES = ("change-me", "replace-")


def is_example_value(value: str) -> bool:
    """Whether this is a placeholder from one of the ``.env`` example files."""
    return value.strip(" \t\"'").lower().startswith(_EXAMPLE_PREFIXES)


def refuse_example_keys(env: Mapping[str, str]) -> None:
    """Stop start-up while any ``FORGE_*_KEY`` still has its example value. Names no values."""
    names = sorted(
        name
        for name, value in env.items()
        if name.startswith("FORGE_") and name.endswith("_KEY") and is_example_value(value)
    )
    if names:
        raise RuntimeError(
            f"{', '.join(names)} still has the public example value. Set a random one, for "
            "example with: openssl rand -hex 32"
        )
