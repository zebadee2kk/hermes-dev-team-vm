"""A quota storm stays bounded and never moves work to paid or uncleared deployments."""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio

from forge_controller.contracts import InferenceDeployment
from forge_controller.model_gateway import forward_chat_completion
from forge_controller.models import Capability, CostClass, ProviderState, Sensitivity
from forge_controller.persistence import create_schema, make_engine, make_session_factory
from forge_controller.placement import WaitingForCompute
from forge_controller.repository import AssuranceRepository

FREE_IDS = [f"provider{index}/free/model" for index in range(5)]
PAID_ID = "vendor/paid/best-model"


def _deployment(identifier: str, **changes) -> InferenceDeployment:
    provider, tier, model = identifier.split("/")
    values = {
        "deployment_id": identifier,
        "provider": provider,
        "model": model,
        "tier": tier,
        "endpoint": f"https://{provider}.invalid/v1",
        "enabled": True,
        "state": ProviderState.AVAILABLE,
        "cost_class": CostClass.PAID if tier == "paid" else CostClass.FREE_API,
        "accepted_sensitivity": {Sensitivity.PUBLIC},
        "capability_scores": {Capability.CODING: 1.0 if tier == "paid" else 0.5},
    }
    return InferenceDeployment(**(values | changes))


@pytest_asyncio.fixture
async def repository(tmp_path):
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'storm.db'}")
    await create_schema(engine)
    yield AssuranceRepository(make_session_factory(engine))
    await engine.dispose()


class Upstream:
    """Answers every request with one status and records which deployment was called."""

    def __init__(self, status: int, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self.headers = headers or {}
        self.called: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        self.called.append(model.removeprefix("forge/deployment/"))
        return httpx.Response(self.status, headers=self.headers, json={"error": "limit"})

    async def ask(self, repository, **options):
        async with httpx.AsyncClient(transport=httpx.MockTransport(self)) as client:
            return await forward_chat_completion(
                repository,
                {"model": "forge/coding", "messages": [], **options.pop("payload", {})},
                litellm_base_url="http://litellm.invalid",
                litellm_master_key="unused",
                client=client,
                **options,
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 502, 503, 504])
async def test_one_request_makes_at_most_two_attempts(repository, status) -> None:
    for identifier in FREE_IDS:
        await repository.upsert_deployment(_deployment(identifier))
    upstream = Upstream(status, {"retry-after": "3600"})

    result = await upstream.ask(repository)

    assert result.status_code == status
    assert len(upstream.called) == 2


@pytest.mark.asyncio
async def test_storm_calls_each_deployment_once_then_waits(repository) -> None:
    for identifier in FREE_IDS:
        await repository.upsert_deployment(_deployment(identifier))
    upstream = Upstream(429, {"retry-after": "3600"})
    waiting = 0

    for _ in range(20):
        try:
            await upstream.ask(repository)
        except WaitingForCompute as exc:
            waiting += 1
            assert exc.retry_at is not None
            assert exc.retry_at > datetime.now(UTC) + timedelta(minutes=50)

    assert sorted(upstream.called) == FREE_IDS
    assert waiting >= 17


@pytest.mark.asyncio
async def test_exhausted_free_compute_never_falls_through_to_paid(repository) -> None:
    await repository.upsert_deployment(_deployment(FREE_IDS[0]))
    await repository.upsert_deployment(_deployment(PAID_ID))
    upstream = Upstream(429, {"retry-after": "3600"})

    # A caller cannot switch paid use on through the request body either.
    for _ in range(3):
        with pytest.raises(WaitingForCompute):
            await upstream.ask(repository, payload={"allow_paid": True})

    assert upstream.called == [FREE_IDS[0]]


@pytest.mark.asyncio
async def test_exhaustion_does_not_send_private_work_to_a_public_only_deployment(repository) -> None:
    private = _deployment(
        FREE_IDS[0], accepted_sensitivity={Sensitivity.PUBLIC, Sensitivity.CONFIDENTIAL}
    )
    await repository.upsert_deployment(private)
    await repository.upsert_deployment(
        _deployment(FREE_IDS[1], capability_scores={Capability.CODING: 1.0})
    )
    upstream = Upstream(429, {"retry-after": "3600"})

    for _ in range(3):
        with pytest.raises(WaitingForCompute):
            await upstream.ask(repository, sensitivity=Sensitivity.CONFIDENTIAL)

    assert upstream.called == [FREE_IDS[0]]
