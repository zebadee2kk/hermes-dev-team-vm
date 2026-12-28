"""The read-only list of open owner decisions (ADR-0015)."""

import asyncio
import os
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from forge_controller.api import create_app
from forge_controller.assurance import DecisionRecord
from forge_controller.models import AuthorityLevel
from forge_controller.persistence import DecisionRow, make_engine, make_session_factory
from forge_controller.repository import AssuranceRepository

CONTROL, OWNER, READ = "c" * 32, "o" * 32, "r" * 32
URL = "/v1/governance/decisions"


def _bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_CONTROL_KEY", CONTROL)
    monkeypatch.setenv("FORGE_OWNER_ACTION_KEY", OWNER)
    monkeypatch.setenv("FORGE_DECISIONS_READ_KEY", READ)
    app = create_app(database_url=f"sqlite+aiosqlite:///{tmp_path / 'f.db'}", auto_create_schema=True)
    with TestClient(app) as value:
        yield value


def _create(
    client, decision_id: str, *, asked_by: str | None = "release-bot", extra=None, **scores
):
    body = {
        "project_id": "P1",
        "decision": {
            "id": decision_id,
            "question": f"Use {decision_id}?",
            "recommendation": "YES",
            "confidence": 0.8,
            "materiality": 0.9,
            "irreversibility": 0.6,
            "consequence": 0.9,
            **scores,
        },
        "evidence_refs": ["anchor:1"],
        "blocked_refs": ["task:1"],
        "why_now": "Work waits.",
        "yes_effect": "Use it.",
        "no_effect": "Keep the old one.",
    }
    if asked_by is not None:
        body["asked_by"] = asked_by
    body |= extra or {}
    response = client.post(URL, json=body, headers=_bearer(CONTROL))
    assert response.status_code == 200, response.text
    return body


def _answer(client, decision_id: str, action: str, seen: int = 0) -> None:
    body = {
        "action": action,
        "actor": "telegram-user:12345",
        "channel": "telegram",
        "answer_id": f"telegram:{decision_id}:{seen}",
        "answers_seen": seen,
    }
    response = client.post(f"{URL}/{decision_id}/owner-action", json=body, headers=_bearer(OWNER))
    assert response.status_code == 200, response.text


def _list(client, **params):
    response = client.get(URL, params=params, headers=_bearer(READ))
    assert response.status_code == 200, response.text
    return response.json()


def _change_payload(client, decision_id: str, *remove: str, **changes) -> None:
    async def change() -> None:
        async with client.app.state.repository.sessions.begin() as session:
            row = await session.get(DecisionRow, decision_id)
            kept = {key: value for key, value in row.payload.items() if key not in remove}
            await session.execute(
                update(DecisionRow)
                .where(DecisionRow.decision_id == decision_id)
                .values(payload={**kept, **changes})
            )

    client.portal.call(change)


def test_an_item_has_everything_the_owner_needs(client) -> None:
    _create(client, "D1")
    result = _list(client)
    assert (result["total_open"], result["next_after"]) == (1, None)
    item = result["decisions"][0]
    assert item.pop("created_at")
    assert item == {
        "decision_id": "D1",
        "project_id": "P1",
        "task_id": None,
        "authority": "L2",
        "question": "Use D1?",
        "recommendation": "YES",
        "why_now": "Work waits.",
        "yes_effect": "Use it.",
        "no_effect": "Keep the old one.",
        "asked_by": "release-bot",
        "realm": None,
        "supersedes": None,
        "options": ["YES", "NO", "DEFER", "MORE_INFO"],
        "evidence_refs": ["anchor:1"],
        "blocked_refs": ["task:1"],
        "last_action": None,
        "last_answered_at": None,
    }


def test_only_open_decisions_for_the_owner_are_listed(client) -> None:
    low = {"confidence": 1.0, "materiality": 0.0, "irreversibility": 0.0, "consequence": 0.0}
    _create(client, "autonomous", **low)
    _create(client, "hard", hard_gate=True)
    _create(client, "later")
    _create(client, "done")
    _answer(client, "later", "DEFER")
    _answer(client, "done", "NO")
    result = _list(client)
    assert [item["decision_id"] for item in result["decisions"]] == ["hard", "later"]
    hard, later = result["decisions"]
    assert hard["authority"] == "L3"
    assert later["last_action"] == "DEFER"
    assert later["last_answered_at"]
    assert "12345" not in str(result)


def test_pages_cover_every_decision_once_also_when_one_closes(client) -> None:
    for number in range(5):
        _create(client, f"D{number}")
    first = _list(client, limit=2)
    assert [item["decision_id"] for item in first["decisions"]] == ["D0", "D1"]
    assert (first["total_open"], first["next_after"]) == (5, "D1")
    _answer(client, "D1", "YES")
    second = _list(client, limit=2, after=first["next_after"])
    assert [item["decision_id"] for item in second["decisions"]] == ["D2", "D3"]
    last = _list(client, limit=2, after=second["next_after"])
    assert [item["decision_id"] for item in last["decisions"]] == ["D4"]
    assert (last["total_open"], last["next_after"]) == (4, None)


def test_bad_page_requests_are_refused(client) -> None:
    for params in ({"limit": 0}, {"limit": 201}, {"limit": "x"}):
        assert client.get(URL, params=params, headers=_bearer(READ)).status_code == 422
    assert client.get(URL, params={"after": "nope"}, headers=_bearer(READ)).status_code == 404


@pytest.mark.parametrize("value", [None, "", "short", CONTROL, OWNER])
def test_without_a_separate_read_key_the_list_is_closed(client, monkeypatch, value) -> None:
    if value is None:
        monkeypatch.delenv("FORGE_DECISIONS_READ_KEY")
    else:
        monkeypatch.setenv("FORGE_DECISIONS_READ_KEY", value)
    assert client.get(URL, headers=_bearer(value or "x")).status_code == 503


def test_records_without_the_new_fields_are_listed(client) -> None:
    body = _create(client, "old")
    new = ("why_now", "yes_effect", "no_effect", "asked_by", "answers")
    _change_payload(client, "old", *new, owner_action="MORE_INFO")
    item = _list(client)["decisions"][0]
    assert [item[name] for name in new[:4]] == [None] * 4
    assert (item["last_action"], item["last_answered_at"]) == ("MORE_INFO", None)
    # The program that asked can still repeat its request.
    again = client.post(URL, json=body, headers=_bearer(CONTROL))
    assert again.status_code == 200
    assert again.json()["prompt"]["why_now"] == "Work waits."


def test_a_record_without_classification_offers_no_answers(client) -> None:
    _create(client, "old")
    _change_payload(client, "old", "classification")
    assert _list(client)["decisions"][0]["options"] == []


def test_a_repeated_request_does_not_change_what_the_owner_sees(client) -> None:
    body = _create(client, "D1")
    changed = {**body, "why_now": "Other text.", "asked_by": "someone-else"}
    again = client.post(URL, json=changed, headers=_bearer(CONTROL))
    assert again.status_code == 200
    assert again.json()["prompt"]["why_now"] == "Work waits."
    item = _list(client)["decisions"][0]
    assert (item["why_now"], item["asked_by"]) == ("Work waits.", "release-bot")


def test_the_realm_is_shown_and_checked(client) -> None:
    for realm in ("home", "business", "shared"):
        _create(client, realm, extra={"realm": realm})
    assert [item["realm"] for item in _list(client)["decisions"]] == ["home", "business", "shared"]
    body = _create(client, "D1")
    wrong = {**body, "realm": "other"}
    assert client.post(URL, json=wrong, headers=_bearer(CONTROL)).status_code == 422


def test_a_replaced_question_leaves_the_list_and_the_new_one_names_it(client) -> None:
    _create(client, "D1", extra={"task_id": "T1"})
    _answer(client, "D1", "DEFER")
    _create(client, "D2", extra={"supersedes": "D1", "task_id": "T1"})
    result = _list(client)
    assert result["total_open"] == 1
    (item,) = result["decisions"]
    assert (item["decision_id"], item["supersedes"]) == ("D2", "D1")
    assert (item["last_action"], item["last_answered_at"]) == (None, None)


def test_answers_that_an_older_controller_dropped_are_shown(client) -> None:
    _create(client, "D1")
    _answer(client, "D1", "DEFER")
    _change_payload(client, "D1", "answers", "opening_evidence_refs")
    item = _list(client)["decisions"][0]
    assert item["last_action"] == "DEFER" and item["last_answered_at"]
    # The older controller has also recorded an action of its own, without a time.
    _change_payload(client, "D1", "answers", owner_action="MORE_INFO")
    item = _list(client)["decisions"][0]
    assert (item["last_action"], item["last_answered_at"]) == ("MORE_INFO", None)


def test_the_total_is_right_for_an_empty_page(client) -> None:
    assert _list(client) == {"decisions": [], "total_open": 0, "next_after": None}
    _create(client, "D1")
    result = _list(client, after="D1")
    assert (result["decisions"], result["total_open"]) == ([], 1)


def test_who_asked_is_optional(client) -> None:
    _create(client, "D1", asked_by=None)
    assert _list(client)["decisions"][0]["asked_by"] is None


def test_paging_on_postgresql_with_equal_times() -> None:
    url = os.environ.get("FORGE_TEST_POSTGRES_URL", "")
    if not url:
        pytest.skip("FORGE_TEST_POSTGRES_URL is not set")

    async def scenario() -> None:
        engine = make_engine(url)
        repository = AssuranceRepository(make_session_factory(engine))
        ids = sorted(f"page-{uuid4()}" for _ in range(5))
        moment = datetime.now(UTC)
        for decision_id in ids:
            await repository.create_decision(
                DecisionRecord(
                    decision_id=decision_id,
                    project_id="P1",
                    question="q",
                    recommendation="r",
                    authority=AuthorityLevel.L2,
                    created_at=moment,
                )
            )
        seen: list[str] = []
        after = None
        while page := (await repository.list_open_owner_decisions(limit=2, after=after))[0]:
            seen += [record.decision_id for record in page]
            after = seen[-1]
        assert [item for item in seen if item in ids] == ids
        assert len(seen) == len(set(seen))
        await engine.dispose()

    asyncio.run(scenario())


def test_page_and_total_describe_the_same_moment_on_postgresql() -> None:
    url = os.environ.get("FORGE_TEST_POSTGRES_URL", "")
    if not url:
        pytest.skip("FORGE_TEST_POSTGRES_URL is not set")

    async def scenario() -> None:
        engine = make_engine(url)
        repository = AssuranceRepository(make_session_factory(engine))
        previous = None
        stop = asyncio.Event()

        async def replace_all_the_time() -> None:
            # Every step opens one decision and closes one or none, so the total keeps moving.
            nonlocal previous
            for number in range(120):
                record = DecisionRecord(
                    decision_id=f"moment-{uuid4()}", project_id="P1", task_id="T", question="q",
                    recommendation="r", authority=AuthorityLevel.L2,
                    supersedes=previous if number % 2 else None,
                )
                await repository.create_decision(record)
                previous = record.decision_id
            stop.set()

        async def read_all_the_time() -> int:
            reads = 0
            while not stop.is_set():
                records, total = await repository.list_open_owner_decisions(limit=100_000)
                assert len(records) == total
                reads += 1
            return reads

        _, *reads = await asyncio.gather(
            replace_all_the_time(), *(read_all_the_time() for _ in range(3))
        )
        assert min(reads) > 5
        await engine.dispose()

    asyncio.run(scenario())
