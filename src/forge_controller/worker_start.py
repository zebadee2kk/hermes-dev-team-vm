"""Start a Hermes worker with a credential for its own task.

Hermes' Kanban dispatcher runs the program named in ``HERMES_BIN`` and tells it the task and
profile in the environment. This program asks the Forge controller for a credential for that
task, puts it in ``FORGE_ASSURANCE_TOKEN`` and then becomes the real ``hermes`` process.

It never prints a credential. If it cannot get one, the worker does not start, so a worker never
does work that it cannot record.
"""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit

import httpx

DEFAULT_KEY_FILE = "/etc/forge/assurance-issue.key"
DEFAULT_TTL_MINUTES = 240

# A worker must never receive these, even when the dispatcher's own environment holds them.
WITHHELD = (
    "FORGE_CONTROL_KEY",
    "FORGE_OWNER_ACTION_KEY",
    "FORGE_DECISIONS_READ_KEY",
    "FORGE_ASSURANCE_SIGNING_KEY",
    "FORGE_ASSURANCE_ISSUE_KEY",
    "FORGE_ASSURANCE_WRITE_KEY",
    "FORGE_ASSURANCE_ISSUE_FILE",
    "FORGE_ASSURANCE_TOKEN",
)


class WorkerStartError(RuntimeError):
    pass


def worker_environment(
    env: Mapping[str, str], *, client: httpx.Client | None = None
) -> dict[str, str]:
    """The worker's environment: the caller's, less the issuing secrets, plus its credential."""
    result = {name: value for name, value in env.items() if name not in WITHHELD}
    grant = _request_credential(env, client)
    result["FORGE_ASSURANCE_TOKEN"] = grant["token"]
    result["FORGE_PROJECT_ID"] = grant["project_id"]
    return result


def _request_credential(env: Mapping[str, str], client: httpx.Client | None) -> dict[str, str]:
    worker = env.get("HERMES_PROFILE", "")
    if not worker:
        raise WorkerStartError("HERMES_PROFILE is not set, so the worker has no name")
    body: dict[str, object] = {
        "task_id": env["HERMES_KANBAN_TASK"],
        "subject_id": worker,
        "ttl_minutes": _ttl(env),
        "lease": _lease(env),
    }
    # Only needed for a task that has no capsule yet; after that the controller knows it.
    project = env.get("FORGE_PROJECT_ID") or env.get("HERMES_TENANT")
    if project:
        body["project_id"] = project

    url = _controller_url(env)
    headers = {"Authorization": f"Bearer {_issue_key(env)}"}
    http = client or httpx.Client(timeout=10)
    try:
        response = http.post(f"{url}/v1/assurance/tokens", json=body, headers=headers)
    except httpx.HTTPError as exc:
        raise WorkerStartError(f"the Forge controller is unreachable: {type(exc).__name__}") from exc
    finally:
        if client is None:
            http.close()
    if response.status_code != 200:
        raise WorkerStartError(f"the Forge controller refused: HTTP {response.status_code}")
    try:
        payload = response.json()
        return {"token": str(payload["token"]), "project_id": str(payload["project_id"])}
    except (ValueError, KeyError, TypeError) as exc:
        raise WorkerStartError("the Forge controller sent an unexpected answer") from exc


def _lease(env: Mapping[str, str]) -> int:
    """The Kanban run number. Hermes gives every claim of a task a new, higher one."""
    value = env.get("HERMES_KANBAN_RUN_ID", "")
    if not value.isascii() or not value.isdigit() or int(value) < 1:
        raise WorkerStartError("HERMES_KANBAN_RUN_ID is not a run number")
    return int(value)


def _ttl(env: Mapping[str, str]) -> int:
    value = env.get("FORGE_ASSURANCE_TTL_MINUTES", str(DEFAULT_TTL_MINUTES))
    try:
        return int(value)
    except ValueError as exc:
        raise WorkerStartError("FORGE_ASSURANCE_TTL_MINUTES must be a whole number") from exc


def _controller_url(env: Mapping[str, str]) -> str:
    url = env.get("FORGE_INTERNAL_URL", "http://127.0.0.1:8080").rstrip("/")
    parts = urlsplit(url)
    local = parts.hostname in {"127.0.0.1", "::1", "localhost"}
    allowed = env.get("FORGE_ALLOW_PLAIN_HTTP_CONTROLLER", "false").lower() == "true"
    if parts.scheme == "https" or (parts.scheme == "http" and (local or allowed)):
        return url
    raise WorkerStartError(
        "FORGE_INTERNAL_URL must use HTTPS or this machine's own address; for a private container "
        "network set FORGE_ALLOW_PLAIN_HTTP_CONTROLLER=true"
    )


def _issue_key(env: Mapping[str, str]) -> str:
    path = Path(env.get("FORGE_ASSURANCE_ISSUE_FILE", DEFAULT_KEY_FILE))
    try:
        key = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise WorkerStartError(f"cannot read the issuing key file {path}") from exc
    if not key:
        raise WorkerStartError(f"the issuing key file {path} is empty")
    return key


def _hermes(env: Mapping[str, str]) -> str:
    wanted = env.get("FORGE_HERMES_BIN", "hermes")
    found = shutil.which(wanted, path=env.get("PATH"))
    if not found:
        raise WorkerStartError(f"cannot find the Hermes program {wanted!r}")
    if Path(found).resolve() == Path(sys.argv[0]).resolve():
        raise WorkerStartError("FORGE_HERMES_BIN points back to this program")
    return found


def main() -> None:
    env = dict(os.environ)
    try:
        hermes = _hermes(env)
        # Hermes also uses HERMES_BIN for its own commands. Those have no task, so they run as is.
        if env.get("HERMES_KANBAN_TASK"):
            env = worker_environment(env)
    except WorkerStartError as exc:
        print(f"forge-worker-start: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    os.execve(hermes, [hermes, *sys.argv[1:]], env)


if __name__ == "__main__":
    main()
