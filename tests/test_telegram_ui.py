from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import BanChatMember, EditMessageText, SendDocument, SendMessage
from aiogram.types import KeyboardButtonRequestChat, ReplyKeyboardMarkup

from app.bot_ui import HOME, MAIN_MENU, confirmation_dialog, summary_text
from app.telegram_ui import (
    PALETTE,
    PremiumEmojiFallback,
    chat_picker_button,
    field,
    screen,
)


def test_home_view_uses_premium_entities_and_colored_actions():
    view = HOME.as_kwargs()
    assert "РейдДозор" in view["text"] and view["parse_mode"] is None
    assert [(entity.type, entity.custom_emoji_id) for entity in view["entities"]] == [
        ("custom_emoji", PALETTE["brand"][1]),
        ("bold", None),
    ]
    channels, groups = MAIN_MENU.inline_keyboard[0]
    assert (channels.style, channels.icon_custom_emoji_id, channels.callback_data) == (
        "primary",
        PALETTE["channel"][1],
        "list:c:0",
    )
    assert groups.icon_custom_emoji_id == PALETTE["group"][1]
    assert MAIN_MENU.inline_keyboard[1][0].style == "success"


@pytest.mark.parametrize(
    ("status", "expected", "partial"),
    [("done", 6235, True), ("done", 200, False), ("running", 6235, False)],
)
def test_scan_report_marks_a_completed_incomplete_sample(status, expected, partial):
    summary = {
        "id": 1,
        "status": status,
        "expected_count": expected,
        "received": 200,
        "checked": 200,
        "known_dates": 200,
        "photo_count": 0,
        "allowed": 199,
        "review": 0,
        "unavailable": 0,
        "deleted": 1,
        "clusters": 0,
        "error": None,
    }
    text = summary_text(summary).as_kwargs()["text"]
    assert ("завершён частично" in text) is partial
    assert ("Telegram предоставил 200 из 6235 участников." in text) is partial


@pytest.mark.parametrize(
    ("action", "style"), [("ban", "danger"), ("remove", "danger"), ("unban", "success")]
)
def test_confirmation_style_describes_the_action_without_changing_payload(
    action, style
):
    intent = {
        "target": 7,
        "target_name": "<Иван & Олег>",
        "chat_title": "Проверка",
        "chat_kind": "supergroup",
        "token": "fixture",
        "source_message_id": None,
    }
    view, markup = confirmation_dialog(-1001, intent, action)
    primary = markup.inline_keyboard[0][0]
    assert (
        primary.style == style and primary.callback_data == "modconfirm:-1001:fixture"
    )
    assert markup.inline_keyboard[0][1].callback_data == "modcancel:-1001:fixture"
    assert (
        "<Иван & Олег>" in view.as_kwargs()["text"]
        and view.as_kwargs()["parse_mode"] is None
    )


async def test_premium_fallback_preserves_buttons_styles_and_utf16_offsets():
    method = SendMessage(chat_id=7, **HOME.as_kwargs(), reply_markup=MAIN_MENU)
    request = AsyncMock(
        side_effect=[
            TelegramBadRequest(method, "Bad Request: BUTTON_ICON_INVALID"),
            True,
        ]
    )
    assert await PremiumEmojiFallback()(request, None, method)
    fallback = request.await_args.args[1]
    assert fallback.text == method.text
    assert fallback.entities == [
        entity for entity in method.entities if entity.type == "bold"
    ]
    button = fallback.reply_markup.inline_keyboard[0][0]
    assert (button.text, button.style, button.callback_data) == (
        "📣 Мои каналы",
        "primary",
        "list:c:0",
    )
    assert button.icon_custom_emoji_id is None
    assert (
        method.reply_markup.inline_keyboard[0][0].icon_custom_emoji_id
        == PALETTE["channel"][1]
    )


async def test_premium_fallback_keeps_reply_keyboard_chat_picker():
    picker = KeyboardButtonRequestChat(
        request_id=1, chat_is_channel=True, bot_is_member=True
    )
    markup = ReplyKeyboardMarkup(
        keyboard=[
            [chat_picker_button("Выбрать канал", channel=True, request_chat=picker)]
        ]
    )
    method = SendMessage(
        chat_id=7, **screen("add", "Подключить чат").as_kwargs(), reply_markup=markup
    )
    request = AsyncMock(
        side_effect=[TelegramBadRequest(method, "Custom emoji is not allowed"), True]
    )
    await PremiumEmojiFallback()(request, None, method)
    button = request.await_args.args[1].reply_markup.keyboard[0][0]
    assert button.request_chat == picker and button.style == "primary"
    assert button.text == "📣 Выбрать канал" and button.icon_custom_emoji_id is None


async def test_premium_fallback_supports_edit_and_document_caption():
    view = screen("export", "Отчёт", field("Проверено", 32))
    edit = EditMessageText(chat_id=7, message_id=1, **view.as_kwargs())
    doc = SendDocument(
        chat_id=7,
        document="file-id",
        **view.as_kwargs(text_key="caption", entities_key="caption_entities"),
    )
    for method, key in ((edit, "entities"), (doc, "caption_entities")):
        request = AsyncMock(
            side_effect=[TelegramBadRequest(method, "Custom emoji not allowed"), True]
        )
        await PremiumEmojiFallback()(request, None, method)
        assert [entity.type for entity in getattr(request.await_args.args[1], key)] == [
            "bold",
            "bold",
        ]


async def test_presentation_fallback_does_not_retry_other_errors_or_moderation():
    message = SendMessage(chat_id=7, **HOME.as_kwargs(), reply_markup=MAIN_MENU)
    ban = BanChatMember(chat_id=-1001, user_id=7)
    errors = [
        TelegramBadRequest(message, "chat not found"),
        TelegramNetworkError(message, "timeout"),
        TelegramBadRequest(ban, "emoji failure"),
    ]
    for error in errors:
        request = AsyncMock(side_effect=error)
        with pytest.raises(type(error)):
            await PremiumEmojiFallback()(request, None, error.method)
        request.assert_awaited_once()
