"""A worker starts with a credential for its own task, and with nothing that can issue others."""

import json
import os
import subprocess
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

from forge_controller import mcp_server
from forge_controller.api import create_app
from forge_controller.assurance_token import describe_token
from forge_controller.contracts import RealityAnchor, TaskCapsule
from forge_controller.worker_start import WITHHELD, WorkerStartError, worker_environment

CONTROL_KEY = "c" * 64
ISSUE_KEY = "i" * 64
SIGNING_KEY = "s" * 64


def _bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def _capsule(task_id: str = "T1", project_id: str = "P1") -> dict[str, object]:
    return TaskCapsule(
        capsule_id=f"C-{task_id}", revision=1, project_id=project_id, task_id=task_id,
        objective="o", acceptance=["a"],
    ).model_dump(mode="json")


@pytest.fixture
def controller(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_CONTROL_KEY", CONTROL_KEY)
    monkeypatch.setenv("FORGE_ASSURANCE_ISSUE_KEY", ISSUE_KEY)
    monkeypatch.setenv("FORGE_ASSURANCE_SIGNING_KEY", SIGNING_KEY)
    for name in ("FORGE_ALLOW_SHARED_ASSURANCE_KEY", "FORGE_ASSURANCE_WRITE_KEY"):
        monkeypatch.delenv(name, raising=False)
    app = create_app(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'start.db'}", auto_create_schema=True
    )
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        yield client


@pytest.fixture
def env(tmp_path) -> dict[str, str]:
    key_file = tmp_path / "issue.key"
    key_file.write_text(ISSUE_KEY + "\n")
    return {
        "PATH": "/usr/bin",
        "HERMES_KANBAN_TASK": "T1",
        "HERMES_KANBAN_RUN_ID": "7",
        "HERMES_PROFILE": "engineering",
        "HERMES_TENANT": "P1",
        "FORGE_ASSURANCE_ISSUE_FILE": str(key_file),
        "FORGE_GATEWAY_KEY": "gateway",
    }


def test_started_worker_can_record_for_its_own_task_only(controller, env) -> None:
    dirty = env | {name: "secret" for name in WITHHELD if name != "FORGE_ASSURANCE_ISSUE_FILE"}
    worker = worker_environment(dirty, client=controller)

    assert set(worker) & set(WITHHELD) == {"FORGE_ASSURANCE_TOKEN"}
    assert "secret" not in worker.values()
    assert worker["FORGE_GATEWAY_KEY"] == "gateway"  # the worker still needs its model access
    assert worker["FORGE_PROJECT_ID"] == "P1"

    headers = _bearer(worker["FORGE_ASSURANCE_TOKEN"])
    assert controller.post("/v1/capsules", json=_capsule(), headers=headers).status_code == 200
    other = controller.post("/v1/capsules", json=_capsule("T2"), headers=headers)
    assert other.status_code == 403
    anchor = RealityAnchor(project_id="P1", task_id="T1", type="t", claim_ref="c", result={})
    stored = controller.post("/v1/anchors", json=anchor.model_dump(mode="json"), headers=headers)
    assert stored.json()["executor"] == "engineering"


def test_project_comes_from_the_capsule_and_cannot_be_overridden(controller, env) -> None:
    del env["HERMES_TENANT"]
    with pytest.raises(WorkerStartError, match="422"):
        worker_environment(env, client=controller)
    controller.post("/v1/capsules", json=_capsule(), headers=_bearer(CONTROL_KEY))
    assert worker_environment(env, client=controller)["FORGE_PROJECT_ID"] == "P1"
    with pytest.raises(WorkerStartError, match="409"):
        worker_environment(env | {"FORGE_PROJECT_ID": "P2"}, client=controller)


def test_issue_key_can_only_issue(controller) -> None:
    headers = _bearer(ISSUE_KEY)
    assert controller.post("/v1/capsules", json=_capsule(), headers=headers).status_code == 401
    assert controller.get("/v1/capsules/T1", headers=headers).status_code == 401
    assert controller.get("/v1/anchors?task_id=T1", headers=headers).status_code == 401
    project = {"project_id": "P1", "name": "n"}
    assert controller.post("/v1/projects", json=project, headers=headers).status_code == 401


def test_latest_capsule_needs_a_credential_for_its_project(controller, env) -> None:
    control = _bearer(CONTROL_KEY)
    for task_id, project_id in (("T1", "P1"), ("T2", "P1"), ("T3", "P2")):
        controller.post("/v1/capsules", json=_capsule(task_id, project_id), headers=control)
    for headers in ({}, _bearer("wrong")):
        assert controller.get("/v1/capsules/T1", headers=headers).status_code == 401
        # The answer must not reveal which tasks exist.
        assert controller.get("/v1/capsules/none", headers=headers).status_code == 401

    worker = _bearer(worker_environment(env, client=controller)["FORGE_ASSURANCE_TOKEN"])
    assert controller.get("/v1/capsules/T1", headers=worker).status_code == 200
    assert controller.get("/v1/capsules/T2", headers=worker).status_code == 200  # a handoff
    hidden = controller.get("/v1/capsules/T3", headers=worker)
    missing = controller.get("/v1/capsules/none", headers=worker)
    assert (hidden.status_code, hidden.json()) == (missing.status_code, missing.json())
    assert hidden.status_code == 404
    assert controller.get("/v1/capsules/T3", headers=control).status_code == 200


def _never(request: httpx.Request) -> httpx.Response:
    raise AssertionError("no request may be sent")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"HERMES_PROFILE": ""}, "HERMES_PROFILE"),
        ({"HERMES_KANBAN_RUN_ID": ""}, "run number"),
        ({"HERMES_KANBAN_RUN_ID": "0"}, "run number"),
        ({"FORGE_ASSURANCE_ISSUE_FILE": "/does/not/exist"}, "cannot read"),
        ({"FORGE_ASSURANCE_TTL_MINUTES": "soon"}, "whole number"),
        ({"FORGE_INTERNAL_URL": "http://controller.example:8080"}, "HTTPS"),
        ({"FORGE_INTERNAL_URL": "ftp://127.0.0.1"}, "HTTPS"),
    ],
)
def test_bad_settings_stop_the_start_before_any_request(env, change, message) -> None:
    client = httpx.Client(transport=httpx.MockTransport(_never))
    with client, pytest.raises(WorkerStartError, match=message):
        worker_environment(env | change, client=client)


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(401, json={"detail": ISSUE_KEY}),
        httpx.Response(302, headers={"location": "https://elsewhere.example/"}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"token": "t"}),
    ],
)
def test_refusals_stop_the_start_and_reveal_no_key(env, answer) -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda _: answer))
    with client, pytest.raises(WorkerStartError) as info:
        worker_environment(env, client=client)
    assert ISSUE_KEY not in str(info.value)


def _run(tmp_path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    hermes = tmp_path / "hermes"
    hermes.write_text(
        f"#!{sys.executable}\nimport json, os, sys\n"
        "print(json.dumps([sys.argv[1:], sorted(os.environ)]))\n"
    )
    hermes.chmod(0o755)
    return subprocess.run(
        [sys.executable, "-m", "forge_controller.worker_start", "-p", "engineering", "chat"],
        env={"PATH": os.environ["PATH"], "FORGE_HERMES_BIN": str(hermes), **env},
        capture_output=True, text=True, check=False, timeout=60,
    )


def test_program_runs_hermes_unchanged_when_there_is_no_task(tmp_path) -> None:
    done = _run(tmp_path, {})
    assert done.returncode == 0, done.stderr
    arguments, names = json.loads(done.stdout)
    assert arguments == ["-p", "engineering", "chat"]
    assert "FORGE_ASSURANCE_TOKEN" not in names


def test_program_does_not_start_hermes_without_a_credential(tmp_path, env) -> None:
    # Port 9 on this machine: nothing listens there.
    del env["PATH"]
    done = _run(tmp_path, env | {"FORGE_INTERNAL_URL": "http://127.0.0.1:9"})
    assert done.returncode == 1
    assert done.stdout == ""
    assert "unreachable" in done.stderr
    assert ISSUE_KEY not in done.stderr


@pytest.mark.asyncio
async def test_mcp_tools_use_the_task_credential(controller, env, monkeypatch) -> None:
    monkeypatch.delenv("FORGE_CONTROL_KEY")
    placeholder = "${FORGE_ASSURANCE_TOKEN}"
    monkeypatch.setenv("FORGE_ASSURANCE_TOKEN", placeholder)
    assert mcp_server._client().writer_key is None  # Hermes passes an unset variable on like this
    assert await mcp_server.assurance_scope() == {"task_credential": False}

    token = worker_environment(env, client=controller)["FORGE_ASSURANCE_TOKEN"]
    monkeypatch.setenv("FORGE_ASSURANCE_TOKEN", token)
    scope = await mcp_server.assurance_scope()
    assert (scope["project_id"], scope["task_id"], scope["subject_id"]) == ("P1", "T1", "engineering")
    assert token not in json.dumps(scope)
    assert describe_token(token).task_id == "T1"

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = mcp_server._client()
        client.client = http
        assert await client.latest_capsule("T1") is None
    assert seen == [f"Bearer {token}"]
