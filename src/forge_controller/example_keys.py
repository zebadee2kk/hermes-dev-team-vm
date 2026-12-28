"""Refuse the key values that this public repository gives as examples.

Run ``python -m forge_controller.example_keys .env`` to check a settings file before an update.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit

_EXAMPLE_PREFIXES = ("change-me", "replace-")
# Existing data can depend on these, so refusing them could stop a working system. Warn instead.
_WARN_ONLY = ("LITELLM_MASTER_KEY", "LITELLM_SALT_KEY", "POSTGRES_PASSWORD")
_DATABASE_URLS = ("DATABASE_URL", "LITELLM_DATABASE_URL")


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


def example_password_warnings(env: Mapping[str, str]) -> list[str]:
    """Say which other secrets still have an example value. Names no values."""
    names = [name for name in _WARN_ONLY if is_example_value(env.get(name, ""))]
    names += [f"the password in {name}" for name in _DATABASE_URLS if _example_password(env, name)]
    return [
        f"{name} still has the public example value. Do not just replace it if the system already "
        "holds data: see 'Example passwords' in integrations/hermes/README.md"
        for name in names
    ]


def _example_password(env: Mapping[str, str], name: str) -> bool:
    try:
        return is_example_value(urlsplit(env.get(name, "").strip("\"'")).password or "")
    except ValueError:
        return False  # Not a readable address; the database driver reports that better.


def main(argv: list[str] | None = None) -> int:
    """Check a settings file. Exit 1 if Forge would refuse to start with it."""
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 1:
        print("usage: python -m forge_controller.example_keys <settings file>", file=sys.stderr)
        return 2
    try:
        lines = Path(arguments[0]).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        print(f"cannot read the settings file: {type(exc).__name__}", file=sys.stderr)
        return 2
    pairs = (line.strip().removeprefix("export ").split("=", 1) for line in lines if "=" in line)
    env = {name.strip(): value for name, value in pairs}
    for warning in example_password_warnings(env):
        print(f"WARNING: {warning}")
    try:
        refuse_example_keys(env)
    except RuntimeError as exc:
        print(f"ERROR: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
