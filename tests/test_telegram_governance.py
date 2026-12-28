from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from forge_controller.assurance import DecisionRecord, DecisionStatus
from forge_controller.models import AuthorityLevel, DecisionAction, DecisionClassification
from forge_controller.telegram_governance import (
    CallbackCodec,
    MobileNotificationRequest,
    TelegramGovernanceError,
    TelegramGovernanceService,
    TelegramNotificationApp,
    TelegramStateStore,
)

OWNER_CHAT = 123456
OWNER_USER = 654321
CALLBACK_KEY = b"t" * 32
NOTIFY_KEY = "n" * 32


class FakeBot:
    def __init__(self) -> None:
        self.webhook_deleted = False
        self.messages: list[dict[str, object]] = []
        self.answers: list[tuple[str, str]] = []
        self.cleared: list[tuple[int, int]] = []
        self.updates: list[dict[str, object]] = []
        self.offsets: list[int] = []

    def delete_webhook(self) -> None:
        self.webhook_deleted = True

    def send_message(self, *, chat_id: int, text: str, reply_markup=None) -> int:
        message_id = len(self.messages) + 10
        self.messages.append(
            {
                "chat_id": chat_id,
                "text": text,
                "reply_markup": reply_markup,
                "message_id": message_id,
            }
        )
        return message_id

    def get_updates(self, *, offset: int, timeout: int = 50):
        self.offsets.append(offset)
        return list(self.updates)

    def answer_callback_query(self, callback_query_id: str, text: str) -> None:
        self.answers.append((callback_query_id, text))

    def clear_keyboard(self, *, chat_id: int, message_id: int) -> None:
        self.cleared.append((chat_id, message_id))


class FakeForge:
    def __init__(self, decisions: list[DecisionRecord]) -> None:
        self.decisions = {decision.decision_id: decision for decision in decisions}
        self.actions: list[tuple[str, DecisionAction]] = []
        self.origins: list[dict[str, object]] = []
        self.conflict = False

    def get_decision(self, decision_id: str) -> DecisionRecord | None:
        return self.decisions.get(decision_id)

    def apply_action(
        self, decision_id: str, action: DecisionAction, **origin: object
    ) -> dict[str, object]:
        self.actions.append((decision_id, action))
        self.origins.append(origin)
        if self.conflict:
            return {"already_handled": True}
        decision = self.decisions[decision_id]
        if action in {DecisionAction.YES, DecisionAction.NO}:
            self.decisions[decision_id] = decision.model_copy(
                update={"status": "RESOLVED", "owner_action": action}
            )
        return {"already_handled": False, "disposition": action.value.lower()}


def _decision(
    decision_id: str = "decision-123",
    *,
    authority: AuthorityLevel = AuthorityLevel.L2,
    defer_allowed: bool = True,
    mobile_summary: str | None = "Safe summary.",
) -> DecisionRecord:
    return DecisionRecord(
        decision_id=decision_id,
        project_id="forge",
        task_id="task-1",
        question="CONFIDENTIAL full question that must never be sent to Telegram",
        recommendation="CONFIDENTIAL internal recommendation",
        mobile_summary=mobile_summary,
        authority=authority,
        classification=DecisionClassification(
            authority=authority,
            autonomous=False,
            defer_allowed=defer_allowed,
            score=0.8,
        ),
    )


def _service(tmp_path: Path, decisions: list[DecisionRecord]):
    bot = FakeBot()
    forge = FakeForge(decisions)
    store = TelegramStateStore(tmp_path / "telegram-state.json")
    codec = CallbackCodec(CALLBACK_KEY, owner_chat_id=OWNER_CHAT, owner_user_id=OWNER_USER)
    service = TelegramGovernanceService(
        bot=bot,
        forge=forge,
        state_store=store,
        codec=codec,
        owner_chat_id=OWNER_CHAT,
        owner_user_id=OWNER_USER,
        timezone="Europe/London",
        digest_hour=19,
    )
    return service, bot, forge, store, codec


def test_callback_is_short_authenticated_and_bound_to_owner() -> None:
    codec = CallbackCodec(CALLBACK_KEY, owner_chat_id=OWNER_CHAT, owner_user_id=OWNER_USER)
    value = codec.encode("x" * 128, DecisionAction.MORE_INFO)
    assert len(value.encode()) <= 64
    key, action = codec.decode(value)
    assert key == codec.decision_key("x" * 128)
    assert action is DecisionAction.MORE_INFO

    tampered = value[:-1] + ("A" if value[-1] != "A" else "B")
    with pytest.raises(TelegramGovernanceError, match="authentication"):
        codec.decode(tampered)

    other_owner = CallbackCodec(
        CALLBACK_KEY,
        owner_chat_id=OWNER_CHAT + 1,
        owner_user_id=OWNER_USER,
    )
    with pytest.raises(TelegramGovernanceError, match="authentication"):
        other_owner.decode(value)


def test_trusted_notify_api_requires_transport_auth_and_safe_summary(tmp_path: Path) -> None:
    decision = _decision()
    service, bot, _, _, _ = _service(tmp_path, [decision])
    client = TestClient(TelegramNotificationApp(service, transport_key=NOTIFY_KEY).app)

    payload = {
        "decision_id": decision.decision_id,
        "mobile_safe": True,
    }
    assert client.post("/v1/notify", json=payload).status_code == 401
    response = client.post(
        "/v1/notify",
        json=payload,
        headers={"Authorization": f"Bearer {NOTIFY_KEY}"},
    )
    assert response.status_code == 200
    assert len(bot.messages) == 1
    text = str(bot.messages[0]["text"])
    assert "Safe summary." in text
    assert decision.question not in text
    assert decision.recommendation not in text

    invalid = client.post(
        "/v1/notify",
        json={**payload, "mobile_safe_summary": "Another text."},
        headers={"Authorization": f"Bearer {NOTIFY_KEY}"},
    )
    assert invalid.status_code == 422


def test_mobile_safe_gate_has_four_buttons_but_l3_omits_defer(tmp_path: Path) -> None:
    l2 = _decision("decision-l2")
    l3 = _decision("decision-l3", authority=AuthorityLevel.L3, defer_allowed=False)
    service, bot, _, _, _ = _service(tmp_path, [l2, l3])
    for decision in (l2, l3):
        service.register_notification(
            MobileNotificationRequest(
                decision_id=decision.decision_id,
                mobile_safe=True,
            )
        )

    l2_labels = [
        button["text"]
        for row in bot.messages[0]["reply_markup"]["inline_keyboard"]
        for button in row
    ]
    assert l2_labels == ["YES", "NO", "DEFER", "MORE INFO"]
    assert all(
        len(button["callback_data"].encode()) <= 64
        for row in bot.messages[0]["reply_markup"]["inline_keyboard"]
        for button in row
    )
    l3_labels = [
        button["text"]
        for row in bot.messages[1]["reply_markup"]["inline_keyboard"]
        for button in row
    ]
    assert l3_labels == ["YES", "NO", "MORE INFO"]


def test_restricted_gate_sends_no_content_and_no_buttons(tmp_path: Path) -> None:
    decision = _decision()
    service, bot, _, _, _ = _service(tmp_path, [decision])
    service.register_notification(
        MobileNotificationRequest(decision_id=decision.decision_id, mobile_safe=False)
    )
    message = bot.messages[0]
    assert message["reply_markup"] is None
    assert "withheld" in str(message["text"]).lower()
    assert decision.question not in str(message["text"])
    assert decision.recommendation not in str(message["text"])


def test_owner_callback_applies_action_and_persists_offset(tmp_path: Path) -> None:
    decision = _decision()
    service, bot, forge, store, codec = _service(tmp_path, [decision])
    notification = service.register_notification(
        MobileNotificationRequest(
            decision_id=decision.decision_id,
            mobile_safe=True,
        )
    )
    bot.updates = [
        {
            "update_id": 42,
            "callback_query": {
                "id": "cb-1",
                "from": {"id": OWNER_USER},
                "data": codec.encode(decision.decision_id, DecisionAction.YES),
                "message": {
                    "message_id": notification.message_id,
                    "chat": {"id": OWNER_CHAT, "type": "private"},
                },
            },
        }
    ]
    assert service.poll_once(timeout=0) == 1
    assert forge.actions == [(decision.decision_id, DecisionAction.YES)]
    assert forge.origins == [
        {
            "actor": f"telegram-user:{OWNER_USER}",
            "answer_id": "telegram:cb-1",
            "answers_seen": 0,
        }
    ]
    assert bot.answers == [("cb-1", "Approved")]
    assert bot.cleared == [(OWNER_CHAT, notification.message_id)]
    restored = store.load()
    assert restored.update_offset == 43
    assert restored.processed_callback_ids == ["cb-1"]


def test_wrong_owner_chat_or_tampered_callback_never_reaches_forge(tmp_path: Path) -> None:
    decision = _decision()
    service, bot, forge, store, codec = _service(tmp_path, [decision])
    notification = service.register_notification(
        MobileNotificationRequest(
            decision_id=decision.decision_id,
            mobile_safe=True,
        )
    )
    valid = codec.encode(decision.decision_id, DecisionAction.NO)
    bad = valid[:-1] + ("A" if valid[-1] != "A" else "B")
    bot.updates = [
        {
            "update_id": 1,
            "callback_query": {
                "id": "wrong-user",
                "from": {"id": OWNER_USER + 1},
                "data": valid,
                "message": {
                    "message_id": notification.message_id,
                    "chat": {"id": OWNER_CHAT, "type": "private"},
                },
            },
        },
        {
            "update_id": 2,
            "callback_query": {
                "id": "wrong-chat",
                "from": {"id": OWNER_USER},
                "data": valid,
                "message": {
                    "message_id": notification.message_id,
                    "chat": {"id": OWNER_CHAT + 1, "type": "private"},
                },
            },
        },
        {
            "update_id": 3,
            "callback_query": {
                "id": "tampered",
                "from": {"id": OWNER_USER},
                "data": bad,
                "message": {
                    "message_id": notification.message_id,
                    "chat": {"id": OWNER_CHAT, "type": "private"},
                },
            },
        },
    ]
    assert service.poll_once(timeout=0) == 3
    assert forge.actions == []
    assert store.load().update_offset == 4


def test_defer_keeps_gate_open_and_daily_digest_resurfaces_only_safe_summary(
    tmp_path: Path,
) -> None:
    decision = _decision()
    service, bot, forge, store, codec = _service(tmp_path, [decision])
    notification = service.register_notification(
        MobileNotificationRequest(
            decision_id=decision.decision_id,
            mobile_safe=True,
        )
    )
    bot.updates = [
        {
            "update_id": 9,
            "callback_query": {
                "id": "cb-defer",
                "from": {"id": OWNER_USER},
                "data": codec.encode(decision.decision_id, DecisionAction.DEFER),
                "message": {
                    "message_id": notification.message_id,
                    "chat": {"id": OWNER_CHAT, "type": "private"},
                },
            },
        }
    ]
    service.poll_once(timeout=0)
    assert forge.actions == [(decision.decision_id, DecisionAction.DEFER)]
    assert bot.cleared == []

    service.maybe_send_daily_digest(
        datetime(2026, 8, 16, 19, 5, tzinfo=ZoneInfo("Europe/London"))
    )
    digest = str(bot.messages[-1]["text"])
    assert "1 open gate" in digest
    assert "Safe summary." in digest
    assert decision.question not in digest
    assert store.load().last_digest_date == "2026-08-16"


def _press(codec, decision, message_id: int, action: DecisionAction) -> dict[str, object]:
    return {
        "update_id": 5,
        "callback_query": {
            "id": "cb-5",
            "from": {"id": OWNER_USER},
            "data": codec.encode(decision.decision_id, action),
            "message": {
                "message_id": message_id,
                "chat": {"id": OWNER_CHAT, "type": "private"},
            },
        },
    }


def _notified(tmp_path: Path):
    decision = _decision()
    service, bot, forge, store, codec = _service(tmp_path, [decision])
    notification = service.register_notification(
        MobileNotificationRequest(
            decision_id=decision.decision_id, mobile_safe=True
        )
    )
    return service, bot, forge, store, codec, decision, notification


def test_a_refused_answer_keeps_the_buttons_while_the_decision_is_open(tmp_path: Path) -> None:
    service, bot, forge, _, codec, decision, notification = _notified(tmp_path)
    forge.conflict = True
    bot.updates = [_press(codec, decision, notification.message_id, DecisionAction.DEFER)]
    service.poll_once(timeout=0)
    assert bot.answers == [("cb-5", "Already handled")]
    assert bot.cleared == []


def test_a_press_for_a_replaced_decision_is_not_an_answer(tmp_path: Path) -> None:
    service, bot, forge, _, codec, decision, notification = _notified(tmp_path)
    forge.decisions[decision.decision_id] = decision.model_copy(
        update={"status": DecisionStatus.SUPERSEDED}
    )
    bot.updates = [_press(codec, decision, notification.message_id, DecisionAction.YES)]
    service.poll_once(timeout=0)
    assert forge.actions == []
    assert "Approved" not in str(bot.answers)


def _replace(forge, decision) -> None:
    forge.decisions[decision.decision_id] = decision.model_copy(
        update={"status": DecisionStatus.SUPERSEDED, "superseded_by": "decision-456"}
    )


@pytest.mark.parametrize("mobile_safe", [True, False])
def test_the_owner_is_told_once_that_a_question_was_replaced(tmp_path: Path, mobile_safe) -> None:
    decision = _decision()
    service, bot, forge, store, codec = _service(tmp_path, [decision])
    sent = service.register_notification(
        MobileNotificationRequest(decision_id=decision.decision_id, mobile_safe=mobile_safe)
    )
    service.report_replaced()
    assert len(bot.messages) == 1  # still open
    _replace(forge, decision)
    service.report_replaced()
    service.report_replaced()
    assert len(bot.messages) == 2
    text = str(bot.messages[1]["text"])
    assert "was replaced" in text and codec.decision_key("decision-456")[:8] in text
    assert ("Safe summary." in text) is mobile_safe
    assert "CONFIDENTIAL" not in text and bot.messages[1]["reply_markup"] is None
    assert bot.cleared == [(OWNER_CHAT, sent.message_id)]
    assert store.load().notifications == {}


def test_a_failed_notice_is_repeated_and_does_not_stop_the_answers(tmp_path: Path) -> None:
    service, bot, forge, store, _, decision, _ = _notified(tmp_path)
    _replace(forge, decision)
    works = bot.send_message

    def refuse(**_):
        raise TelegramGovernanceError("Telegram sendMessage failed with HTTP 500")

    bot.send_message = refuse
    service.report_replaced()
    assert list(store.load().notifications) == [decision.decision_id]
    # The daily clean-up does not drop it either.
    assert service._open_notifications_and_prune() == []
    assert list(store.load().notifications) == [decision.decision_id]
    bot.send_message = works
    service.report_replaced()
    assert "was replaced" in str(bot.messages[-1]["text"])


def test_an_unusable_name_in_old_state_does_not_stop_the_service(tmp_path: Path) -> None:
    _, _, _, store, _, decision, notification = _notified(tmp_path)
    state = store.load()
    state.notifications["a/b"] = notification.model_copy(update={"decision_id": "a/b"})
    store.save(state)
    service, *_ = _service(tmp_path, [decision])
    assert list(service.state.notifications) == [decision.decision_id]


def test_a_decision_without_a_phone_text_cannot_be_sent_with_buttons(tmp_path: Path) -> None:
    decision = _decision(mobile_summary=None)
    service, bot, _, _, _ = _service(tmp_path, [decision])
    with pytest.raises(TelegramGovernanceError, match="no text"):
        service.register_notification(
            MobileNotificationRequest(decision_id=decision.decision_id, mobile_safe=True)
        )
    assert bot.messages == []


def test_a_message_whose_text_is_not_the_stored_one_cannot_be_answered(tmp_path: Path) -> None:
    service, bot, forge, _, codec, decision, notification = _notified(tmp_path)
    service.state.notifications[decision.decision_id].mobile_safe_summary = "Something else."
    bot.updates = [_press(codec, decision, notification.message_id, DecisionAction.YES)]
    service.poll_once(timeout=0)
    assert forge.actions == []
    assert "out of date" in str(bot.answers)


def test_telegram_refusing_a_late_reply_does_not_block_later_answers(tmp_path: Path) -> None:
    service, bot, forge, store, codec, decision, notification = _notified(tmp_path)

    def refuse(*_args, **_kwargs):
        raise TelegramGovernanceError("Telegram answerCallbackQuery failed with HTTP 400")

    bot.answer_callback_query = refuse
    bot.clear_keyboard = refuse
    bot.updates = [_press(codec, decision, notification.message_id, DecisionAction.YES)]
    assert service.poll_once(timeout=0) == 1
    assert forge.actions == [(decision.decision_id, DecisionAction.YES)]
    assert store.load().update_offset == 6


def test_initialize_explicitly_switches_to_long_polling(tmp_path: Path) -> None:
    service, bot, _, _, _ = _service(tmp_path, [])
    service.initialize()
    assert bot.webhook_deleted is True
