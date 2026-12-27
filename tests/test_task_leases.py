"""When a newer worker takes over a task, results from the older one are refused."""

import asyncio
import os

import pytest
from fastapi.testclient import TestClient

from forge_controller.api import create_app
from forge_controller.assurance_token import AssuranceScope
from forge_controller.contracts import RealityAnchor, TaskCapsule
from forge_controller.persistence import create_schema, make_engine, make_session_factory, utcnow
from forge_controller.repository import AssuranceRepository, StaleLease

CONTROL_KEY = "c" * 64
CONTROL = {"Authorization": f"Bearer {CONTROL_KEY}"}
POSTGRES = os.environ.get("FORGE_TEST_POSTGRES_URL", "")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_CONTROL_KEY", CONTROL_KEY)
    monkeypatch.setenv("FORGE_ASSURANCE_SIGNING_KEY", "s" * 64)
    app = create_app(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'lease.db'}", auto_create_schema=True
    )
    with TestClient(app) as test_client:
        yield test_client


def _issue(client, lease, worker="worker-1", task_id="T1"):
    body = {"project_id": "P1", "task_id": task_id, "subject_id": worker, "lease": lease}
    return client.post("/v1/assurance/tokens", json=body, headers=CONTROL)


def _headers(response) -> dict[str, str]:
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def _capsule(revision: int, task_id: str = "T1") -> dict[str, object]:
    return TaskCapsule(
        capsule_id=f"C-{task_id}", revision=revision, project_id="P1", task_id=task_id,
        objective="o", acceptance=["a"],
    ).model_dump(mode="json")


def _anchor(anchor_id: str) -> dict[str, object]:
    return RealityAnchor(
        anchor_id=anchor_id, project_id="P1", task_id="T1", type="t", claim_ref="c", result={}
    ).model_dump(mode="json")


def test_a_newer_lease_shuts_out_the_stalled_worker(client) -> None:
    first = _headers(_issue(client, 4, "worker-1"))
    assert client.post("/v1/capsules", json=_capsule(1), headers=first).status_code == 200

    second = _headers(_issue(client, 9, "worker-2"))
    # The stalled worker wakes up. New work, new evidence and an exact repeat are all refused.
    late = client.post("/v1/capsules", json=_capsule(2), headers=first)
    assert late.status_code == 409
    assert "replaced by 9" in late.json()["detail"]
    assert client.post("/v1/capsules", json=_capsule(1), headers=first).status_code == 409
    assert client.post("/v1/anchors", json=_anchor("A1"), headers=first).status_code == 409

    assert client.post("/v1/capsules", json=_capsule(2), headers=second).status_code == 200
    assert client.post("/v1/anchors", json=_anchor("A2"), headers=second).status_code == 200
    anchors = client.get("/v1/anchors?task_id=T1", headers=CONTROL).json()
    assert [(a["anchor_id"], a["executor"]) for a in anchors] == [("A2", "worker-2")]
    history = client.get("/v1/capsules/T1/history", headers=CONTROL).json()
    assert [c["revision"] for c in history] == [1, 2]


def test_an_older_or_shared_number_cannot_be_claimed(client) -> None:
    _headers(_issue(client, 5, "worker-1"))
    again = _headers(_issue(client, 5, "worker-1"))  # the same worker restarted
    assert _issue(client, 5, "worker-2").status_code == 409
    assert _issue(client, 4, "worker-2").status_code == 409
    assert _issue(client, None, "worker-2").status_code == 409
    assert client.post("/v1/capsules", json=_capsule(1), headers=again).status_code == 200


def test_a_credential_without_a_number_stops_when_leases_begin(client) -> None:
    unnumbered = _headers(_issue(client, None))
    assert client.post("/v1/capsules", json=_capsule(1), headers=unnumbered).status_code == 200
    _headers(_issue(client, 1))
    assert client.post("/v1/capsules", json=_capsule(2), headers=unnumbered).status_code == 409


def test_each_task_has_its_own_number(client) -> None:
    first = _headers(_issue(client, 8, task_id="T1"))
    second = _headers(_issue(client, 3, task_id="T2"))
    assert client.post("/v1/capsules", json=_capsule(1), headers=first).status_code == 200
    assert client.post("/v1/capsules", json=_capsule(1, "T2"), headers=second).status_code == 200


@pytest.mark.parametrize("lease", [0, -1, 2**31, "x"])
def test_invalid_numbers_are_refused(client, lease) -> None:
    assert _issue(client, lease).status_code == 422


def _holder(lease: int) -> AssuranceScope:
    return AssuranceScope(
        project_id="P1", task_id="T1", subject_id="w", lease=lease, expires_at=utcnow()
    )


@pytest.mark.asyncio
async def test_a_lease_that_the_controller_never_recorded_is_refused(tmp_path) -> None:
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'lost.db'}")
    await create_schema(engine)
    repository = AssuranceRepository(make_session_factory(engine))
    with pytest.raises(StaleLease):
        await repository.record_anchor(
            RealityAnchor.model_validate(_anchor("A1")), holder=_holder(3)
        )
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.skipif(not POSTGRES, reason="set FORGE_TEST_POSTGRES_URL to an empty test database")
async def test_a_claim_waits_for_a_write_in_progress() -> None:
    """The write that got in first commits; only then does the newer lease start."""
    engine = make_engine(POSTGRES)
    await create_schema(engine)
    repository = AssuranceRepository(make_session_factory(engine))
    task = {"project_id": "P1", "task_id": "T1"}
    try:
        await repository.claim_lease(**task, subject_id="w", lease=1)
        async with repository.sessions.begin() as session:
            await repository._require_current_lease(session, _holder(1))
            claim = asyncio.create_task(
                repository.claim_lease(**task, subject_id="w2", lease=2)
            )
            await asyncio.sleep(0.5)
            assert not claim.done()
        await asyncio.wait_for(claim, 5)
        with pytest.raises(StaleLease):
            await repository.save_capsule(
                TaskCapsule.model_validate(_capsule(1)), holder=_holder(1)
            )
        # Many workers claiming the first number at once: exactly one gets it.
        results = await asyncio.gather(
            *(
                repository.claim_lease(
                    project_id="P1", task_id="T2", subject_id=f"w{index}", lease=1
                )
                for index in range(8)
            ),
            return_exceptions=True,
        )
        assert sum(result is None for result in results) == 1
        assert sum(isinstance(result, StaleLease) for result in results) == 7
    finally:
        await engine.dispose()
