"""Every state-changing controller endpoint refuses unauthenticated and wrongly-scoped callers."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from forge_controller.api import create_app
from forge_controller.assurance_token import issue_token
from forge_controller.contracts import InferenceDeployment, RealityAnchor, TaskCapsule
from forge_controller.evidence_cli import EvidenceError, submit_anchor
from forge_controller.governance_api import router as governance_router
from forge_controller.mcp_server import ForgeAssuranceClient
from forge_controller.models import Capability, CostClass, Sensitivity
from forge_controller.persistence import (
    InferenceDeploymentRow,
    ProjectRow,
    QuotaObservationRow,
    RealityAnchorRow,
    TaskCapsuleRow,
)

CONTROL_KEY = "c" * 64
WRITER_KEY = "w" * 64
SIGNING_KEY = "s" * 64
GATEWAY_KEY = "g" * 64


def _bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


DEPLOYMENT = InferenceDeployment(
    deployment_id="fake/free/model",
    provider="fake",
    model="model",
    tier="free",
    endpoint="https://fake.invalid/v1",
    enabled=True,
    cost_class=CostClass.FREE_API,
    accepted_sensitivity={Sensitivity.PUBLIC},
    capability_scores={Capability.CODING: 0.9},
)
CAPSULE = TaskCapsule(
    capsule_id="C1", revision=1, project_id="P1", task_id="T1", objective="o", acceptance=["a"]
)
ANCHOR = RealityAnchor(
    anchor_id="A1", project_id="P1", task_id="T1", type="test", claim_ref="tests",
    result={"passed": True},
)
OBSERVATION = {
    "provider": "fake",
    "model": "model",
    "deployment_id": DEPLOYMENT.deployment_id,
    "status_code": 429,
    "headers": {"x-ratelimit-remaining-requests": "0"},
}

# (method, path, body, table written, scope)
CONTROL_WRITES = [
    ("POST", "/v1/projects", {"project_id": "P2", "name": "x"}, ProjectRow),
    ("PUT", "/v1/deployments", DEPLOYMENT.model_dump(mode="json"), InferenceDeploymentRow),
    (
        "POST",
        f"/v1/deployments/{DEPLOYMENT.deployment_id}/observations",
        OBSERVATION,
        QuotaObservationRow,
    ),
]
ASSURANCE_WRITES = [
    ("POST", "/v1/capsules", CAPSULE.model_dump(mode="json"), TaskCapsuleRow),
    ("POST", "/v1/anchors", ANCHOR.model_dump(mode="json"), RealityAnchorRow),
]
ALL_WRITES = CONTROL_WRITES + ASSURANCE_WRITES

# Non-GET routes that are deliberately open: they persist nothing.
UNAUTHENTICATED_ALLOWLIST = {
    ("POST", "/v1/route"),  # read-only placement over stored candidates
    ("POST", "/v1/quota/classify"),  # pure function
    ("POST", "/v1/decisions/classify"),  # pure function; governed persistence is /v1/governance
}


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("FORGE_CONTROL_KEY", CONTROL_KEY)
    monkeypatch.setenv("FORGE_OWNER_ACTION_KEY", "o" * 32)
    monkeypatch.setenv("FORGE_ASSURANCE_WRITE_KEY", WRITER_KEY)
    monkeypatch.setenv("FORGE_ASSURANCE_SIGNING_KEY", SIGNING_KEY)
    monkeypatch.delenv("FORGE_ALLOW_SHARED_ASSURANCE_KEY", raising=False)
    monkeypatch.setenv("FORGE_GATEWAY_KEY", GATEWAY_KEY)
    return monkeypatch


def _client(tmp_path) -> TestClient:
    app = create_app(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'auth.db'}", auto_create_schema=True
    )
    return TestClient(app)


def _seed_deployment(client: TestClient) -> None:
    response = client.put(
        "/v1/deployments", json=DEPLOYMENT.model_dump(mode="json"), headers=_bearer(CONTROL_KEY)
    )
    assert response.status_code == 200


def _token(client: TestClient, **changes) -> str:
    scope = {"project_id": "P1", "task_id": "T1", "subject_id": "worker-1", **changes}
    response = client.post("/v1/assurance/tokens", json=scope, headers=_bearer(CONTROL_KEY))
    assert response.status_code == 200, response.text
    return response.json()["token"]


def _rows(client: TestClient, record) -> int:
    factory = client.app.state.repository.sessions

    async def count() -> int:
        async with factory() as session:
            return (await session.execute(select(func.count()).select_from(record))).scalar_one()

    return client.portal.call(count)


def _send(client: TestClient, method: str, path: str, body, headers=None):
    return client.request(method, path, json=body, headers=headers or {})


@pytest.mark.parametrize(("method", "path", "body", "record"), ALL_WRITES)
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer "},
        {"Authorization": "Bearer wrong"},
        {"Authorization": CONTROL_KEY},  # missing Bearer scheme
        _bearer(GATEWAY_KEY),  # inference credential is not a write credential
    ],
    ids=["none", "empty", "wrong", "no-scheme", "gateway-key"],
)
def test_writes_refuse_unauthenticated_and_gateway_credentials(
    tmp_path, env, method, path, body, record, headers
) -> None:
    with _client(tmp_path) as client:
        _seed_deployment(client)
        before = _rows(client, record)
        assert _send(client, method, path, body, headers).status_code == 401
        assert _rows(client, record) == before


@pytest.mark.parametrize(("method", "path", "body", "record"), CONTROL_WRITES)
def test_assurance_writer_key_cannot_perform_control_writes(
    tmp_path, env, method, path, body, record
) -> None:
    with _client(tmp_path) as client:
        _seed_deployment(client)
        before = _rows(client, record)
        assert _send(client, method, path, body, _bearer(WRITER_KEY)).status_code == 401
        assert _rows(client, record) == before


def test_assurance_writer_key_cannot_resolve_owner_decisions(tmp_path, env) -> None:
    with _client(tmp_path) as client:
        response = client.post(
            "/v1/governance/decisions/D1/owner-action",
            json={
                "action": "YES",
                "actor": "telegram-user:1",
                "channel": "telegram",
                "answer_id": "telegram:1",
                "answers_seen": 0,
            },
            headers=_bearer(WRITER_KEY),
        )
        assert response.status_code == 401


@pytest.mark.parametrize(("method", "path", "body", "record"), ALL_WRITES)
def test_writes_fail_closed_when_no_credential_is_configured(
    tmp_path, monkeypatch, method, path, body, record
) -> None:
    monkeypatch.delenv("FORGE_CONTROL_KEY", raising=False)
    monkeypatch.delenv("FORGE_ASSURANCE_WRITE_KEY", raising=False)
    monkeypatch.delenv("FORGE_ASSURANCE_SIGNING_KEY", raising=False)
    with _client(tmp_path) as client:
        before = _rows(client, record)
        # Even a request that looks authenticated is refused when nothing is configured.
        assert _send(client, method, path, body, _bearer("anything")).status_code == 503
        assert _send(client, method, path, body).status_code == 503
        assert _rows(client, record) == before


def test_authorised_flows_still_work(tmp_path, env) -> None:
    with _client(tmp_path) as client:
        control = _bearer(CONTROL_KEY)
        writer = _bearer(_token(client))
        assert client.post("/v1/projects", json={"project_id": "P1", "name": "d"},
                           headers=control).status_code == 200
        _seed_deployment(client)
        # Worker lane: a task credential checkpoints capsules and records anchors.
        assert client.post("/v1/capsules", json=CAPSULE.model_dump(mode="json"),
                           headers=writer).status_code == 200
        assert client.post("/v1/anchors", json=ANCHOR.model_dump(mode="json"),
                           headers=writer).status_code == 200
        # The control plane may do the same.
        second = CAPSULE.model_copy(update={"revision": 2})
        assert client.post("/v1/capsules", json=second.model_dump(mode="json"),
                           headers=control).status_code == 200
        assert client.post(f"/v1/deployments/{DEPLOYMENT.deployment_id}/observations",
                           json=OBSERVATION, headers=control).status_code == 200
        assert _rows(client, ProjectRow) == 1
        assert _rows(client, TaskCapsuleRow) == 2
        assert _rows(client, RealityAnchorRow) == 1
        assert _rows(client, QuotaObservationRow) == 1


def test_shared_writer_key_works_only_when_explicitly_allowed(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("FORGE_CONTROL_KEY", raising=False)
    monkeypatch.setenv("FORGE_ASSURANCE_WRITE_KEY", WRITER_KEY)
    monkeypatch.setenv("FORGE_ASSURANCE_SIGNING_KEY", SIGNING_KEY)
    monkeypatch.delenv("FORGE_ALLOW_SHARED_ASSURANCE_KEY", raising=False)
    with _client(tmp_path) as client:
        for path, body in (("/v1/capsules", CAPSULE), ("/v1/anchors", ANCHOR)):
            assert client.post(path, json=body.model_dump(mode="json"),
                               headers=_bearer(WRITER_KEY)).status_code == 401
        monkeypatch.setenv("FORGE_ALLOW_SHARED_ASSURANCE_KEY", "true")
        assert client.post("/v1/capsules", json=CAPSULE.model_dump(mode="json"),
                           headers=_bearer(WRITER_KEY)).status_code == 200
        # Control-only writes still fail closed without a control key.
        assert client.post("/v1/projects", json={"project_id": "P1", "name": "d"},
                           headers=_bearer(WRITER_KEY)).status_code == 503


def test_every_mutating_route_is_authenticated_or_explicitly_allowlisted(tmp_path, env) -> None:
    """Structural guard: a new non-GET route must authorise or be allowlisted on purpose.

    Handlers authorise in their body (after FastAPI validates typed request bodies), so this
    checks each mutating handler's source for an authorisation call; the parametrised tests
    above prove the behaviour for each write endpoint with valid bodies.
    """
    import inspect

    with _client(tmp_path) as client:
        mutating = {}
        # app.routes does not list the routes of an included router in current FastAPI versions.
        for route in [*client.app.routes, *governance_router.routes]:
            for method in getattr(route, "methods", set()) - {"GET", "HEAD", "OPTIONS"}:
                mutating[(method, route.path)] = route.endpoint
    assert UNAUTHENTICATED_ALLOWLIST <= set(mutating)
    assert ("POST", "/v1/governance/decisions/{decision_id}/owner-action") in mutating
    unguarded = [
        key
        for key, endpoint in sorted(mutating.items())
        if key not in UNAUTHENTICATED_ALLOWLIST
        and not any(
            call in inspect.getsource(endpoint)
            for call in ("_authorize_control(", "_authorize_assurance_write(",
                         "_authorize_model_gateway(", "_authorize_token_issue(",
                         "_authorize_owner_action(")
        )
    ]
    assert unguarded == []


@pytest.mark.parametrize("path", ["/v1/models"])
def test_model_gateway_fails_closed_without_key(tmp_path, monkeypatch, path) -> None:
    monkeypatch.delenv("FORGE_GATEWAY_KEY", raising=False)
    with _client(tmp_path) as client:
        assert client.get(path).status_code == 503
        assert client.post("/v1/chat/completions", json={"model": "forge/coding"}).status_code == 503


def test_model_gateway_rejects_other_scopes_and_accepts_gateway_key(tmp_path, env) -> None:
    with _client(tmp_path) as client:
        for key in (CONTROL_KEY, WRITER_KEY, "wrong"):
            assert client.get("/v1/models", headers=_bearer(key)).status_code == 401
        assert client.get("/v1/models").status_code == 401
        assert client.get("/v1/models", headers=_bearer(GATEWAY_KEY)).status_code == 200


def test_mcp_facade_sends_writer_credential_for_assurance_writes() -> None:
    seen: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.headers.get("authorization")))
        return httpx.Response(200, json=json.loads(request.content))

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = ForgeAssuranceClient("http://forge.invalid", writer_key=WRITER_KEY, client=http)
            await client.checkpoint_capsule(CAPSULE)
            await client.record_reality_anchor(ANCHOR)
            # No credential configured at all: refuse locally rather than send anonymously.
            bare = ForgeAssuranceClient("http://forge.invalid", client=http)
            with pytest.raises(RuntimeError, match="FORGE_ASSURANCE_TOKEN"):
                await bare.checkpoint_capsule(CAPSULE)

    asyncio.run(scenario())
    assert seen == [
        ("POST", "/v1/capsules", f"Bearer {WRITER_KEY}"),
        ("POST", "/v1/anchors", f"Bearer {WRITER_KEY}"),
    ]


def test_evidence_cli_submits_with_env_credential(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def fake_post(url, *, json, headers, timeout):
        captured["headers"] = headers
        return httpx.Response(200, json=json, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.delenv("FORGE_CONTROL_KEY", raising=False)
    monkeypatch.delenv("FORGE_ASSURANCE_WRITE_KEY", raising=False)
    with pytest.raises(EvidenceError, match="FORGE_ASSURANCE_TOKEN"):
        submit_anchor(ANCHOR, "http://127.0.0.1:8080")
    assert captured == {}

    monkeypatch.setenv("FORGE_ASSURANCE_TOKEN", "task-token")
    monkeypatch.setenv("FORGE_ASSURANCE_WRITE_KEY", WRITER_KEY)
    submit_anchor(ANCHOR, "http://127.0.0.1:8080")
    assert captured["headers"] == {"Authorization": "Bearer task-token"}


@pytest.mark.parametrize(("method", "path", "body", "record"), ASSURANCE_WRITES)
@pytest.mark.parametrize("scope", [{"task_id": "T2"}, {"project_id": "P2"}])
def test_worker_cannot_write_for_another_task(
    tmp_path, env, method, path, body, record, scope
) -> None:
    with _client(tmp_path) as client:
        other = _bearer(_token(client, **scope))
        assert _send(client, method, path, body, other).status_code == 403
        assert _rows(client, record) == 0
        assert _send(client, method, path, body, _bearer(_token(client))).status_code == 200


def test_evidence_is_recorded_under_the_worker_in_the_credential(tmp_path, env) -> None:
    with _client(tmp_path) as client:
        writer = _bearer(_token(client))
        body = ANCHOR.model_dump(mode="json")
        forged = body | {"executor": "reviewer-1"}
        assert client.post("/v1/anchors", json=forged, headers=writer).status_code == 403
        assert _rows(client, RealityAnchorRow) == 0
        assert client.post("/v1/anchors", json=body, headers=writer).json()["executor"] == "worker-1"
        stored = client.get("/v1/anchors?task_id=T1", headers=_bearer(CONTROL_KEY)).json()
        assert [anchor["executor"] for anchor in stored] == ["worker-1"]


def test_changed_expired_or_foreign_task_credentials_are_refused(tmp_path, env) -> None:
    body = CAPSULE.model_dump(mode="json")
    now = datetime.now(UTC)
    scope = {"project_id": "P1", "task_id": "T1", "subject_id": "worker-1", "ttl_minutes": 5}
    expired, _ = issue_token(SIGNING_KEY, **scope, now=now - timedelta(minutes=6))
    foreign, _ = issue_token("x" * 64, **scope, now=now)
    with _client(tmp_path) as client:
        prefix, _, signature = _token(client, task_id="T2").split(".")
        _, wanted, _ = foreign.split(".")
        swapped = f"{prefix}.{wanted}.{signature}"
        for token in (expired, foreign, swapped, f"{prefix}.", f"{prefix}.a.b.c", f"{prefix}.é.é"):
            headers = {"Authorization": f"Bearer {token}".encode("latin-1")}
            assert client.post("/v1/capsules", json=body, headers=headers).status_code == 401, token
        assert _rows(client, TaskCapsuleRow) == 0


@pytest.mark.parametrize("key", [None, "too-short"])
def test_task_credentials_need_a_strong_signing_key(tmp_path, env, key) -> None:
    token, _ = issue_token(
        SIGNING_KEY, project_id="P1", task_id="T1", subject_id="w", ttl_minutes=5,
        now=datetime.now(UTC),
    )
    if key is None:
        env.delenv("FORGE_ASSURANCE_SIGNING_KEY")
    else:
        env.setenv("FORGE_ASSURANCE_SIGNING_KEY", key)
    scope = {"project_id": "P1", "task_id": "T1", "subject_id": "w"}
    with _client(tmp_path) as client:
        issue = client.post("/v1/assurance/tokens", json=scope, headers=_bearer(CONTROL_KEY))
        assert issue.status_code == 503
        write = client.post(
            "/v1/capsules", json=CAPSULE.model_dump(mode="json"), headers=_bearer(token)
        )
        assert write.status_code == 503


def test_only_the_control_plane_can_issue_task_credentials(tmp_path, env) -> None:
    scope = {"project_id": "P1", "task_id": "T2", "subject_id": "worker-1"}
    with _client(tmp_path) as client:
        for key in (WRITER_KEY, GATEWAY_KEY, _token(client), "wrong"):
            response = client.post("/v1/assurance/tokens", json=scope, headers=_bearer(key))
            assert response.status_code == 401
        too_long = scope | {"ttl_minutes": 481}
        response = client.post("/v1/assurance/tokens", json=too_long, headers=_bearer(CONTROL_KEY))
        assert response.status_code == 422


def test_a_task_credential_gives_no_other_access(tmp_path, env) -> None:
    with _client(tmp_path) as client:
        _seed_deployment(client)
        token = _bearer(_token(client))
        for method, path, body, _ in CONTROL_WRITES:
            assert _send(client, method, path, body, token).status_code == 401
        assert client.get("/v1/anchors?task_id=T1", headers=token).status_code == 401


def test_capsule_cannot_move_to_another_project(tmp_path, env) -> None:
    with _client(tmp_path) as client:
        control = _bearer(CONTROL_KEY)
        moved = CAPSULE.model_copy(update={"revision": 2, "project_id": "P2"})
        first = client.post("/v1/capsules", json=CAPSULE.model_dump(mode="json"), headers=control)
        second = client.post("/v1/capsules", json=moved.model_dump(mode="json"), headers=control)
        assert (first.status_code, second.status_code) == (200, 409)
