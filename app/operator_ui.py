import base64

from aiogram.types import BufferedInputFile, CallbackQuery

from app.chats import Denied
from app.config import Settings
from app.operator_pairing import send_request
from app.telegram_ui import keyboard, screen

OPERATOR_ACTIONS = {"opaccount", "opqr", "opstatus", "opaudit"}
STATES = {
    "none": "Аккаунт ещё не подключён. Запросите QR-код.",
    "waiting": "Telegram ждёт подтверждения входа. QR действует около 30 секунд.",
    "expired": "Срок QR-кода истёк. Запросите новый.",
    "ready": "Аккаунт владельца подключён.",
    "wrong_account": "QR подтвердил другой аккаунт. Отсканируйте код аккаунтом владельца канала.",
    "two_factor": "Telegram запрашивает пароль двухэтапной защиты. Для такого входа используйте личный SSH-терминал.",
    "outside_window": "Этот интервал вышел за пределы 48 часов в журнале Telegram.",
    "busy": "Предыдущая операция ещё выполняется.",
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


async def operator_menu(
    query: CallbackQuery, settings: Settings, channel: dict, actor: int, action: str
) -> None:
    if not operator_enabled(settings, channel, actor):
        raise Denied("Вход доступен только настроенному владельцу канала.")
    chat_id = channel["id"]
    back = [("К чату", f"chat:{chat_id}")]
    audit_available = settings.operator_audit_start and settings.operator_audit_end
    controls = keyboard(
        [("Получить QR", f"opqr:{chat_id}"), ("Проверить вход", f"opstatus:{chat_id}")],
        [("Выгрузить вступления", f"opaudit:{chat_id}")] if audit_available else [],
        back,
    )
    if action == "opaccount":
        body = (
            "Подтверждение QR создаст сессию твоего аккаунта Telegram на сервере. "
            "Открой QR на другом экране и отсканируй его через Telegram → Настройки → Устройства."
        )
    elif action == "opqr":
        result = await send_request("start", chat_id, actor)
        if result.get("image"):
            await query.message.answer_photo(
                BufferedInputFile(
                    base64.b64decode(result["image"]), filename="telegram-login.png"
                ),
                caption="Подтверди вход своим аккаунтом владельца в Telegram. QR действует около 30 секунд.",
                protect_content=True,
                reply_markup=keyboard([("Проверить вход", f"opstatus:{chat_id}")]),
            )
            return
        body = STATES.get(result["state"], "Telegram не подтвердил подключение.")
    elif action == "opaudit":
        if not audit_available:
            raise Denied("Интервал аудита пока не задан.")
        result = await send_request(
            "audit",
            chat_id,
            actor,
            start=settings.operator_audit_start.isoformat(),
            end=settings.operator_audit_end.isoformat(),
        )
        if result["state"] == "audit":
            await query.message.answer_document(
                BufferedInputFile(
                    base64.b64decode(result["file"]),
                    filename=f"audit-{result['id']}.csv",
                ),
                caption=f"Аудит №{result['id']} · вступивших {result['count']}. CSV для проверки.",
                protect_content=True,
            )
            return
        body = STATES.get(result["state"], "Не удалось прочитать журнал Telegram.")
    else:
        result = await send_request("status", chat_id, actor)
        body = STATES.get(result["state"], "Telegram не подтвердил подключение.")
    await query.message.answer(
        **screen("profile", "Аккаунт для аудита", body).as_kwargs(),
        reply_markup=controls,
    )
