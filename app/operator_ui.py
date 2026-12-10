import base64
from argparse import ArgumentTypeError

from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    KeyboardButton,
    KeyboardButtonRequestUsers,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from aiogram.utils.formatting import Code, Text

from app.admin_appointment import get_member
from app.chats import Denied
from app.config import Settings
from app.operator_pairing import send_request
from app.raid_operator import parse_timestamp
from app.telegram_ui import keyboard, screen

OPERATOR_ACTIONS = {
    "opaccount",
    "opselect",
    "opqr",
    "opstatus",
    "opaudit",
    "opmembers",
    "opreport",
}
OPERATOR_PICKER_ID = -1
STATES = {
    "none": "Аккаунт ещё не подключён. Запросите QR-код.",
    "waiting": "Telegram ждёт подтверждения входа. QR действует около 30 секунд.",
    "expired": "Срок QR-кода истёк. Запросите новый.",
    "ready": "Аккаунт для аудита подключён.",
    "connected_other": "Другой аккаунт уже подключён. Завершите его сессию в Telegram → Настройки → Устройства и выберите новый аккаунт снова.",
    "wrong_account": "QR подтвердил другой аккаунт. Выберите нужный аккаунт и запросите новый QR.",
    "two_factor": "Telegram запрашивает пароль двухэтапной защиты. Для такого входа используйте личный SSH-терминал.",
    "outside_window": "Укажите завершившийся интервал и часовой пояс.",
    "reauthorize": "Сессия Telegram закончилась. Подключите аккаунт снова.",
    "account_changed": "Аккаунт для аудита изменился. Запустите новую выгрузку.",
    "busy": "Предыдущая операция ещё выполняется.",
    "audit_running": "Собираю вступления из журнала Telegram. Через несколько секунд откройте отчёт.",
    "no_audit": "Выгрузка ещё не запускалась.",
    "report_saved": "Отчёт сохранён на сервере. Размер файла превышает лимит выдачи через меню.",
    "unavailable": "Сервис входа недоступен. Повторите позже.",
}


def operator_enabled(settings: Settings | None, channel: dict, actor: int) -> bool:
    return bool(
        settings
        and channel["kind"] == "channel"
        and settings.operator_account_id == actor
        and settings.operator_channel_id == channel["id"]
    )


async def send_audit_result(message: Message, chat_id: int, result: dict) -> None:
    if result["state"] == "audit":
        coverage = result.get("coverage")
        if coverage is None:
            caption = f"Аудит №{result['id']} · журнал Telegram. Вступлений в интервале · {result['count']}."
        else:
            total = coverage["total"]
            scope = (
                f"{coverage['visible']} из {total}"
                if total is not None
                else f"{coverage['visible']} (общее число неизвестно)"
            )
            partial = (
                "Охват частичный. "
                if total is not None and coverage["visible"] < total
                else ""
            )
            caption = (
                f"Аудит №{result['id']} · текущий список подписчиков.\n"
                f"Получено · {scope}. С датой вступления · {coverage['dated']}.\n"
                f"{partial}Вступили в выбранном интервале · {result['count']}. CSV для проверки."
            )
        await message.answer_document(
            BufferedInputFile(
                base64.b64decode(result["file"]),
                filename=f"audit-{result['id']}.csv",
            ),
            caption=caption,
            protect_content=True,
        )
        return
    if result["state"] == "flood":
        body = f"Telegram ограничил выгрузку. Повторите запрос через {result['seconds']} с."
    else:
        body = STATES.get(result["state"], "Не удалось прочитать журнал Telegram.")
    await message.answer(
        body, reply_markup=keyboard([("Проверить выгрузку", f"opreport:{chat_id}")])
    )


async def custom_audit(
    message: Message, chat_id: int, actor: int, arguments: str
) -> None:
    try:
        begin, end = arguments.split()
        parsed_begin, parsed_end = parse_timestamp(begin), parse_timestamp(end)
    except (ValueError, ArgumentTypeError):
        await message.answer(
            **Text(
                "Укажите начало и конец с часовым поясом. Формат\n",
                Code("/raidaudit 2026-12-09T18:40+02:00 2026-12-09T18:50+02:00"),
            ).as_kwargs()
        )
        return
    result = await send_request(
        "audit",
        chat_id,
        actor,
        start=parsed_begin.isoformat(),
        end=parsed_end.isoformat(),
    )
    await send_audit_result(message, chat_id, result)


async def send_login_qr(
    message: Message, chat_id: int, result: dict, label: str
) -> str | None:
    if result.get("image"):
        await message.answer_photo(
            BufferedInputFile(
                base64.b64decode(result["image"]), filename="telegram-login.png"
            ),
            caption=f"Подтверди вход аккаунтом «{label}» в Telegram. QR действует около 30 секунд.",
            protect_content=True,
            reply_markup=keyboard([("Проверить вход", f"opstatus:{chat_id}")]),
        )
        return None
    return STATES.get(result["state"], "Telegram не подтвердил подключение.")


async def select_operator_account(
    message: Message, bot, settings: Settings, channel: dict, target: int
) -> None:
    actor = message.from_user.id
    if not operator_enabled(settings, channel, actor):
        raise Denied("Выбор аккаунта доступен владельцу канала.")
    chat_id = channel["id"]
    member = await get_member(bot, chat_id, target)
    if member.user.is_bot or not (
        member.status == "creator"
        or member.status == "administrator"
        and getattr(member, "can_restrict_members", False)
    ):
        raise Denied(
            "Сначала назначьте этот аккаунт администратором с правом исключать подписчиков."
        )
    name = "".join(
        character
        for character in (getattr(member.user, "first_name", "") or "")
        if character.isprintable()
    ).strip()[:80]
    await message.answer(
        "Аккаунт для входа выбран.", reply_markup=ReplyKeyboardRemove()
    )
    result = await send_request("start", chat_id, actor, target=target)
    body = await send_login_qr(
        message, chat_id, result, name or "выбранный администратор"
    )
    if body:
        await message.answer(
            body,
            reply_markup=keyboard([("Аккаунт для аудита", f"opaccount:{chat_id}")]),
        )


async def operator_menu(
    query: CallbackQuery, settings: Settings, channel: dict, actor: int, action: str
) -> None:
    if not operator_enabled(settings, channel, actor):
        raise Denied("Вход доступен только настроенному владельцу канала.")
    chat_id = channel["id"]
    back = [("К чату", f"chat:{chat_id}")]
    audit_available = settings.operator_audit_start and settings.operator_audit_end
    controls = keyboard(
        [
            ("Выбрать аккаунт", f"opselect:{chat_id}"),
            ("Проверить вход", f"opstatus:{chat_id}"),
        ],
        [("QR для владельца", f"opqr:{chat_id}")],
        [("Выгрузить вступления", f"opaudit:{chat_id}")] if audit_available else [],
        [("Список подписчиков", f"opmembers:{chat_id}")] if audit_available else [],
        [("Проверить выгрузку", f"opreport:{chat_id}")],
        back,
    )
    if action == "opaccount":
        body = (
            "Выбери свой второй аккаунт, который уже администрирует канал. "
            "Подтверждение QR создаст сессию выбранного аккаунта на сервере. "
            "Открой QR на другом экране и отсканируй его через Telegram → Настройки → Устройства. "
            "Другой интервал можно задать командой /raidaudit."
        )
    elif action == "opselect":
        await query.message.answer(
            "Выбери аккаунт администратора канала для аудита.",
            reply_markup=ReplyKeyboardMarkup(
                resize_keyboard=True,
                one_time_keyboard=True,
                keyboard=[
                    [
                        KeyboardButton(
                            text="Выбрать аккаунт",
                            request_users=KeyboardButtonRequestUsers(
                                request_id=OPERATOR_PICKER_ID,
                                user_is_bot=False,
                                max_quantity=1,
                            ),
                        )
                    ]
                ],
            ),
        )
        return
    elif action == "opqr":
        result = await send_request("start", chat_id, actor)
        body = await send_login_qr(query.message, chat_id, result, "владелец канала")
        if body is None:
            return
    elif action in {"opaudit", "opmembers"}:
        if not audit_available:
            raise Denied("Интервал аудита пока не задан.")
        result = await send_request(
            "audit",
            chat_id,
            actor,
            start=settings.operator_audit_start.isoformat(),
            end=settings.operator_audit_end.isoformat(),
            participants=action == "opmembers",
        )
        await send_audit_result(query.message, chat_id, result)
        return
    elif action == "opreport":
        result = await send_request("audit_status", chat_id, actor)
        await send_audit_result(query.message, chat_id, result)
        return
    else:
        result = await send_request("status", chat_id, actor)
        body = STATES.get(result["state"], "Telegram не подтвердил подключение.")
    await query.message.answer(
        **screen("profile", "Аккаунт для аудита", body).as_kwargs(),
        reply_markup=controls,
    )
