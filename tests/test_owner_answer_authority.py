"""Only the owner channel may record an owner answer, and each answer counts once (ADR-0014)."""

import asyncio
import os
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from forge_controller.api import create_app
from forge_controller.assurance import DecisionRecord
from forge_controller.governance import apply_owner_action
from forge_controller.governance_api import router
from forge_controller.models import AuthorityLevel, DecisionAction, DecisionClassification
from forge_controller.persistence import (
    Base,
    DecisionRow,
    make_engine,
    make_session_factory,
)
from forge_controller.repository import AssuranceRepository, DecisionConflict
from forge_controller.telegram_governance import ForgeGovernanceClient

KEYS = {
    "FORGE_CONTROL_KEY": "c" * 32,
    "FORGE_OWNER_ACTION_KEY": "o" * 32,
    "FORGE_DECISIONS_READ_KEY": "r" * 32,
    "FORGE_GATEWAY_KEY": "g" * 32,
    "FORGE_ASSURANCE_SIGNING_KEY": "s" * 32,
    "FORGE_ASSURANCE_ISSUE_KEY": "i" * 32,
    "FORGE_ASSURANCE_WRITE_KEY": "w" * 32,
}
CONTROL, OWNER = KEYS["FORGE_CONTROL_KEY"], KEYS["FORGE_OWNER_ACTION_KEY"]
READ = KEYS["FORGE_DECISIONS_READ_KEY"]
ACTION = "/v1/governance/decisions/D1/owner-action"


def _bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def _decision(decision_id: str = "D1", **changes) -> dict[str, object]:
    return {
        "project_id": "P1",
        "decision": {
            "id": decision_id,
            "question": f"Use {decision_id}?",
            "recommendation": "YES",
            "confidence": 0.8,
            "materiality": 0.9,
            "irreversibility": 0.6,
            "consequence": 0.9,
        },
        "why_now": "Work waits.",
        "yes_effect": "Use it.",
        "no_effect": "Keep the old one.",
        **changes,
    }


def _answer(action: str = "YES", answer_id: str = "telegram:1", seen: int = 0, **changes):
    return {
        "action": action,
        "actor": "telegram-user:1",
        "channel": "telegram",
        "answer_id": answer_id,
        "answers_seen": seen,
        **changes,
    }


@pytest.fixture
def client(tmp_path, monkeypatch):
    for name, value in KEYS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("FORGE_ALLOW_SHARED_ASSURANCE_KEY", "true")
    app = create_app(database_url=f"sqlite+aiosqlite:///{tmp_path / 'f.db'}", auto_create_schema=True)
    with TestClient(app) as value:
        value.post("/v1/projects", json={"project_id": "P1", "name": "d"}, headers=_bearer(CONTROL))
        created = value.post("/v1/governance/decisions", json=_decision(), headers=_bearer(CONTROL))
        assert created.status_code == 200, created.text
        yield value


def _read(client, decision_id="D1"):
    return client.get(f"/v1/governance/decisions/{decision_id}", headers=_bearer(CONTROL)).json()


def _events(client, kind):
    events = client.portal.call(client.app.state.repository.list_events)
    return [event["payload"] for event in events if event["event_type"] == kind]


# Every governance endpoint with a valid body, and the only keys that it accepts.
GOVERNANCE = [
    ("POST", "/v1/governance/decisions", _decision("D2"), {CONTROL}),
    ("GET", "/v1/governance/decisions", None, {READ}),
    ("GET", "/v1/governance/decisions/{decision_id}", None, {CONTROL, OWNER}),
    ("POST", "/v1/governance/decisions/{decision_id}/owner-action", _answer(), {OWNER}),
    (
        "POST",
        "/v1/governance/trust/ingest",
        {
            "project_id": "P1",
            "content_ref": "web:a",
            "content": "text",
            "source": {"kind": "web", "url": "https://example.invalid"},
        },
        {CONTROL},
    ),
    (
        "POST",
        "/v1/governance/denials",
        {"project_id": "P1", "task_id": "T1", "signature": "s", "reason": "r"},
        {CONTROL},
    ),
    (
        "POST",
        "/v1/governance/denials/safe-alternative",
        {"project_id": "P1", "task_id": "T1", "signature": "s"},
        {CONTROL},
    ),
    (
        "GET",
        "/v1/governance/denials/state?project_id=P1&task_id=T1&signature=s",
        None,
        {CONTROL},
    ),
]


@pytest.mark.parametrize("name", [*KEYS, "none", "wrong"])
@pytest.mark.parametrize(
    "method, path, body, accepted", GOVERNANCE, ids=[f"{m} {p[15:60]}" for m, p, _, _ in GOVERNANCE]
)
def test_each_key_on_each_governance_endpoint(client, name, method, path, body, accepted) -> None:
    key = KEYS.get(name, "x" * 32)
    headers = {} if name == "none" else _bearer(key)
    url = path.replace("{decision_id}", "D1")
    response = client.request(method, url, json=body, headers=headers)
    assert response.status_code == (200 if key in accepted else 401), response.text


def test_the_matrix_covers_every_governance_route() -> None:
    routes = {(method, route.path) for route in router.routes for method in route.methods}
    assert routes == {(method, path.split("?")[0]) for method, path, _, _ in GOVERNANCE}


@pytest.mark.parametrize("key", [OWNER, READ])
def test_the_owner_side_keys_open_nothing_outside_governance(client, key) -> None:
    owner = _bearer(key)
    assert client.post(
        "/v1/projects", json={"project_id": "P2", "name": "x"}, headers=owner
    ).status_code == 401
    scope = {"project_id": "P1", "task_id": "T1", "subject_id": "w"}
    assert client.post("/v1/assurance/tokens", json=scope, headers=owner).status_code == 401
    assert client.get("/v1/models", headers=owner).status_code == 401
    assert client.get("/v1/capsules/T1", headers=owner).status_code == 401


def test_a_refused_key_changes_nothing(client) -> None:
    assert client.post(ACTION, json=_answer(), headers=_bearer(CONTROL)).status_code == 401
    record = _read(client)
    assert (record["status"], record["owner_action"], record["answers"]) == ("OPEN", None, [])
    assert _events(client, "decision.owner_action") == []


@pytest.mark.parametrize("value", [None, "", "short", CONTROL, KEYS["FORGE_GATEWAY_KEY"]])
def test_no_separate_key_means_no_answers(client, monkeypatch, value) -> None:
    if value is None:
        monkeypatch.delenv("FORGE_OWNER_ACTION_KEY")
    else:
        monkeypatch.setenv("FORGE_OWNER_ACTION_KEY", value)
    for key in (value or "x", CONTROL):
        assert client.post(ACTION, json=_answer(), headers=_bearer(key)).status_code == 503
    assert _read(client)["status"] == "OPEN"


def test_actor_channel_and_time_of_every_answer_are_kept(client) -> None:
    owner = _bearer(OWNER)
    for seen, action in enumerate(["DEFER", "MORE_INFO", "YES"]):
        body = _answer(action, f"telegram:{seen}", seen)
        assert client.post(ACTION, json=body, headers=owner).status_code == 200
    record = _read(client)
    assert [answer["action"] for answer in record["answers"]] == ["DEFER", "MORE_INFO", "YES"]
    assert {answer["actor"] for answer in record["answers"]} == {"telegram-user:1"}
    assert {answer["channel"] for answer in record["answers"]} == {"telegram"}
    assert record["answers"][-1]["answered_at"] == record["resolved_at"]
    events = _events(client, "decision.owner_action")
    assert [event["answer_id"] for event in events] == ["telegram:0", "telegram:1", "telegram:2"]
    assert all(event["actor"] and event["channel"] and event["answered_at"] for event in events)


@pytest.mark.parametrize("missing", ["actor", "channel", "answer_id", "answers_seen"])
def test_an_answer_without_its_origin_is_refused(client, missing) -> None:
    body = _answer()
    del body[missing]
    assert client.post(ACTION, json=body, headers=_bearer(OWNER)).status_code == 422
    unknown = _answer(channel="web")
    assert client.post(ACTION, json=unknown, headers=_bearer(OWNER)).status_code == 422


def test_repeated_and_outdated_answers_are_refused(client) -> None:
    owner = _bearer(OWNER)
    first = _answer("DEFER", "telegram:1", 0)
    assert client.post(ACTION, json=first, headers=owner).status_code == 200
    # The same request again, and the same button press sent with the new state.
    assert client.post(ACTION, json=first, headers=owner).status_code == 409
    assert client.post(ACTION, json={**first, "answers_seen": 1}, headers=owner).status_code == 409
    # Another press that was based on the state before the first answer.
    assert client.post(ACTION, json=_answer("YES", "telegram:2", 0), headers=owner).status_code == 409
    record = _read(client)
    assert record["status"] == "OPEN"
    assert len(record["answers"]) == len(_events(client, "decision.owner_action")) == 1


def test_a_new_target_closes_the_old_question(client) -> None:
    control, owner = _bearer(CONTROL), _bearer(OWNER)
    new = _decision("D2", supersedes="D1")
    assert client.post("/v1/governance/decisions", json=new, headers=control).status_code == 200
    # The same request again changes nothing.
    assert client.post("/v1/governance/decisions", json=new, headers=control).status_code == 200
    assert client.post(ACTION, json=_answer(), headers=owner).status_code == 409
    assert _read(client)["status"] == "SUPERSEDED"
    assert _read(client)["owner_action"] is None
    assert _read(client, "D2")["status"] == "OPEN"
    assert _events(client, "decision.superseded") == [{"decision_id": "D1", "superseded_by": "D2"}]


def test_only_an_open_question_of_the_same_project_can_be_superseded(client) -> None:
    control, owner = _bearer(CONTROL), _bearer(OWNER)

    def create(decision_id, **changes):
        body = _decision(decision_id, **changes)
        return client.post("/v1/governance/decisions", json=body, headers=control).status_code

    assert create("D2", supersedes="missing") == 409
    assert create("D2", supersedes="D2") == 409
    assert create("D2", supersedes="D1", project_id="P2") == 409
    assert client.post(ACTION, json=_answer(), headers=owner).status_code == 200
    assert create("D2", supersedes="D1") == 409
    assert _read(client)["owner_action"] == "YES"
    assert client.get("/v1/governance/decisions/D2", headers=control).status_code == 404


def test_records_from_before_this_change_stay_usable(client) -> None:
    async def make_old() -> None:
        async with client.app.state.repository.sessions.begin() as session:
            row = await session.get(DecisionRow, "D1")
            old = {key: value for key, value in row.payload.items() if key != "answers"}
            await session.execute(
                update(DecisionRow)
                .where(DecisionRow.decision_id == "D1")
                .values(payload={**old, "owner_action": "DEFER"})
            )

    client.portal.call(make_old)
    assert _read(client)["answers"] == []
    assert client.post(ACTION, json=_answer(), headers=_bearer(OWNER)).status_code == 200
    assert _read(client)["status"] == "RESOLVED"


def test_the_telegram_client_fits_the_real_api(client) -> None:
    def forward(request: httpx.Request) -> httpx.Response:
        answer = client.request(
            request.method, request.url.path, content=request.content, headers=dict(request.headers)
        )
        return httpx.Response(answer.status_code, content=answer.content)

    with httpx.Client(transport=httpx.MockTransport(forward)) as http:
        forge = ForgeGovernanceClient("http://forge.invalid", OWNER, client=http)
        origin = {"actor": "telegram-user:1", "answer_id": "telegram:1", "answers_seen": 0}
        assert forge.get_decision("D1").answers == []
        assert forge.apply_action("D1", DecisionAction.YES, **origin)["disposition"] == "approved"
        assert forge.apply_action("D1", DecisionAction.YES, **origin) == {"already_handled": True}


DATABASES = ["sqlite", "postgresql"]


@pytest.mark.parametrize("database", DATABASES)
def test_of_many_answers_at_once_exactly_one_counts(tmp_path, database) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'race.db'}"
    if database == "postgresql":
        url = os.environ.get("FORGE_TEST_POSTGRES_URL", "")
        if not url:
            pytest.skip("FORGE_TEST_POSTGRES_URL is not set")

    async def scenario() -> None:
        engine = make_engine(url)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        repository = AssuranceRepository(make_session_factory(engine))
        ids = [f"race-{uuid4()}" for _ in range(5)]

        def record(decision_id: str, supersedes: str | None = None) -> DecisionRecord:
            return DecisionRecord(
                decision_id=decision_id,
                project_id="P1",
                question="q",
                recommendation="r",
                authority=AuthorityLevel.L2,
                classification=DecisionClassification(
                    authority=AuthorityLevel.L2, autonomous=False, defer_allowed=True, score=0.8
                ),
                supersedes=supersedes,
            )

        def answer(decision_id: str, number: int, action: DecisionAction):
            return repository.answer_decision(
                decision_id,
                lambda current: apply_owner_action(
                    current,
                    current.classification,
                    action,
                    answer_id=f"a{number}",
                    actor="owner",
                    channel="telegram",
                    answers_seen=0,
                ),
            )

        for decision_id in ids:
            # Creating the same decision many times stores it once.
            created = await asyncio.gather(
                *(repository.create_decision(record(decision_id)) for _ in range(4))
            )
            assert sorted(created) == [False, False, False, True]
            # DEFER leaves it open, so the status alone would let every answer through.
            results = await asyncio.gather(
                *(answer(decision_id, n, DecisionAction.DEFER) for n in range(6)),
                repository.create_decision(record(f"{decision_id}-new", supersedes=decision_id)),
                return_exceptions=True,
            )
            stored = await repository.get_decision(decision_id)
            assert stored is not None
            answers = [item for item in results[:-1] if not isinstance(item, Exception)]
            assert len(answers) == len(stored.answers) <= 1
            assert all(
                isinstance(item, (RuntimeError, DecisionConflict))
                for item in results
                if isinstance(item, Exception)
            ), results
            replaced = await repository.get_decision(f"{decision_id}-new")
            assert (replaced is not None) == (stored.status.value == "SUPERSEDED")
            events = [
                event["event_type"]
                for event in await repository.list_events()
                if event["payload"].get("decision_id") == decision_id
            ]
            assert len(events) == len(stored.answers) + (replaced is not None) >= 1
        await engine.dispose()

    asyncio.run(scenario())
