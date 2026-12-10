import asyncio
import json
from datetime import UTC, datetime
from time import time

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardMarkup,
    KeyboardButton,
    KeyboardButtonRequestChat,
    KeyboardButtonRequestUsers,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from aiogram.utils.formatting import Bold, Code, Text, as_list

from app.admin_appointment import (
    appoint_admin,
    cancel_appointment,
    prepare_appointment,
    start_appointment,
)
from app.campaigns import campaigns, create_campaign, revoke_campaign
from app.challenges import approve_request
from app.chats import (
    Denied,
    cancel_disconnect,
    connect_chat,
    disconnect_chat,
    invalidate_chat_reviews,
    prepare_disconnect,
    require_admin,
)
from app.config import Settings
from app.database import Database, execute
from app.moderation import Moderation
from app.operator_ui import (
    OPERATOR_ACTIONS,
    OPERATOR_PICKER_ID,
    custom_audit,
    operator_enabled,
    operator_menu,
    select_operator_account,
)
from app.scans import report, save_report, set_scan_state, start_scan
from app.telegram_ui import (
    PALETTE,
    chat_picker_button,
    field,
    inline_button,
    keyboard,
    screen,
)

MODES = {
    "monitoring": "Мониторинг",
    "safe": "Безопасная защита",
    "intelligent": "Интеллектуальная защита",
    "emergency": "Аварийный режим",
    "advertising": "Рекламный режим",
}
SCAN_STATES = {
    "queued": "в очереди",
    "running": "в работе",
    "paused": "на паузе",
    "cancelled": "отменён",
    "failed": "ошибка",
    "done": "завершён",
}
INCIDENT_LABELS = {
    "advertising": "Реклама",
    "attack": "Подтверждённый инцидент",
    "natural": "Естественный прирост",
}


def add_source_button(
    markup: InlineKeyboardMarkup, chat: int, kind: str, message_id: int | None
) -> None:
    if message_id and kind == "supergroup" and chat < -(10**12):
        markup.inline_keyboard.insert(
            0,
            [
                inline_button(
                    "Исходное сообщение",
                    icon="link",
                    style="primary",
                    url=f"https://t.me/c/{-chat - 10**12}/{message_id}",
                )
            ],
        )


def confirmation_dialog(
    chat: int, intent: dict, action: str
) -> tuple[Text, InlineKeyboardMarkup]:
    labels = {
        "ban": ("Бессрочно заблокировать", "Заблокировать"),
        "remove": (
            "Исключить участника",
            "Исключить",
        ),
        "unban": ("Снять блокировку", "Снять блокировку"),
    }
    title, button = labels[action]
    target = (
        f"{intent['target']} · {intent['target_name']}"
        if intent["target_name"]
        else str(intent["target"])
    )
    lines = [
        field("Чат", f"{intent['chat_title']} ({chat})"),
        field("Участник", target),
        "",
    ]
    if action == "remove":
        lines.append("Участник сможет вступить снова через 5 минут.")
    if action != "unban":
        lines.append("Перед подтверждением проверьте исходное сообщение и его автора.")
        if intent["chat_kind"] in {"supergroup", "channel"}:
            lines.append("Telegram может удалить сообщения этого участника.")
    lines.append("Подтверждение действует 3 минуты.")
    icon, style = ("yes", "success") if action == "unban" else ("no", "danger")
    markup = keyboard(
        [
            inline_button(
                button,
                icon=icon,
                style=style,
                callback_data=f"modconfirm:{chat}:{intent['token']}",
            ),
            ("Отмена", f"modcancel:{chat}:{intent['token']}"),
        ]
    )
    add_source_button(markup, chat, intent["chat_kind"], intent["source_message_id"])
    return screen(icon, f"{title}?", as_list(*lines)), markup


MAIN_MENU = keyboard(
    [("Мои каналы", "list:c:0"), ("Мои группы", "list:g:0")],
    [("Подключить чат", "connect"), ("Помощь", "help")],
)
HOME = screen(
    "brand",
    "РейдДозор",
    as_list(
        "Вступления, аномалии и проверка аудитории в одном меню.",
        "Выберите канал или группу. Если чат ещё не подключён, добавьте бота администратором.",
        sep="\n\n",
    ),
)
HELP = screen(
    "help",
    "Как пользоваться РейдДозором",
    as_list(
        Text(
            Bold("Подключение"),
            "\nДобавьте бота администратором и выберите чат. Можно отправить ",
            Code("/connect @username"),
            " или ",
            Code("/connect ID"),
            ". Команды управления доступны в личном чате с ботом.",
        ),
        Text(
            Bold("DeepScan"),
            "\nПроверяет доступную аудиторию и показывает полноту данных. Подозрительные записи попадают на ручную проверку.",
        ),
        as_list(
            Bold("Команды для администраторов"),
            Code("/whitelist ID_чата ID_участника add|remove"),
            Code("/campaign ID_чата начало конец прирост название"),
            Code("/revoke ID_чата ID_кампании"),
            Code("/unban ID_чата ID_участника"),
            "Время кампаний указывайте в UTC.",
        ),
        sep="\n\n",
    ),
)
COMMANDS_HELP = "Форматы команд доступны через /help."


def utc(value: int | None) -> str:
    return (
        datetime.fromtimestamp(value, UTC).strftime("%d.%m.%Y %H:%M UTC")
        if value is not None
        else "—"
    )


def summary_text(summary: dict) -> Text:
    expected = summary["expected_count"]
    status = summary["status"]
    received = summary["received"]
    partial = status == "done" and expected is not None and received < expected
    coverage = (
        f"{min(100, 100 * summary['checked'] / expected):.1f}%"
        if expected
        else "неизвестна"
    )
    lines = [
        field("Статус", "завершён частично" if partial else SCAN_STATES[status]),
        field("Полнота проверки", coverage),
        "",
        Bold("Охват"),
        field(
            "Участников по данным Telegram", expected if expected is not None else "—"
        ),
        field("Получено уникальных участников", received),
        field("Проверено профилей", summary["checked"]),
        field("С датой вступления", summary["known_dates"]),
        field("Проверено аватарок", summary["photo_count"]),
        "",
        Bold("Результаты"),
        field("Без оснований для проверки", summary["allowed"]),
        field("На ручную проверку", summary["review"]),
        field("Недоступные профили", summary["unavailable"]),
        field("Удалённые аккаунты по данным Telegram", summary["deleted"]),
        field("Временные кластеры", summary["clusters"]),
        "",
    ]
    if partial:
        lines.extend([f"Telegram предоставил {received} из {expected} участников.", ""])
    lines.append(
        "DeepScan только анализирует аудиторию. Исключение участников выполняет администратор."
    )
    if summary["error"]:
        lines.extend(["", summary["error"]])
    return screen("scan", f"DeepScan №{summary['id']}", as_list(*lines))


async def accessible(db: Database, bot: Bot, chat: int, user: int) -> dict:
    row = await db.one(
        """
        SELECT c.*,s.mode,s.paused FROM chats c JOIN chat_settings s ON s.chat_id=c.id WHERE c.id=:chat
    """,
        chat=chat,
    )
    if not row:
        raise Denied("Подключите этот чат.")
    await require_admin(bot, chat, user)
    return row


def integer(value: str, positive: bool = False) -> int:
    try:
        if len(value) > 20 or not value.lstrip("-").isascii():
            raise ValueError
        number = int(value)
        if not -(2**63) < number < 2**63 or (positive and number <= 0):
            raise ValueError
        return number
    except ValueError as issue:
        raise Denied("Некорректный числовой идентификатор.") from issue


async def display(
    query: CallbackQuery, body: Text, markup: InlineKeyboardMarkup
) -> None:
    try:
        await query.message.edit_text(**body.as_kwargs(), reply_markup=markup)
    except TelegramBadRequest as issue:
        if "message is not modified" not in str(issue).lower():
            raise


async def chat_card(
    query: CallbackQuery,
    db: Database,
    bot: Bot,
    chat: dict,
    settings: Settings | None = None,
) -> None:
    chat_id = chat["id"]
    counts = await db.one(
        """
        SELECT (SELECT count(*) FROM detected_incidents WHERE chat_id=:chat) AS incidents,
               (SELECT count(*) FROM moderation_actions WHERE chat_id=:chat AND status='done' AND action='ban') AS bans,
               (SELECT count(*) FROM risk_assessments WHERE chat_id=:chat AND action='review') AS reviews,
               (SELECT max(finished_at) FROM scan_jobs WHERE chat_id=:chat AND status='done') AS scanned
    """,
        chat=chat_id,
    )
    size = await bot.get_chat_member_count(chat_id)
    state = (
        "на паузе" if chat["paused"] else "активна" if chat["active"] else "отключена"
    )
    body = screen(
        "channel" if chat["kind"] == "channel" else "group",
        chat["title"],
        as_list(
            field("ID чата", chat_id),
            field("Участников", size),
            field("Защита", state.capitalize()),
            field("Режим", MODES[chat["mode"]]),
            field("Подключён", utc(chat["connected_at"])),
            "",
            Bold("Активность"),
            field("Инциденты", counts["incidents"]),
            field("Блокировки", counts["bans"]),
            field("Ожидают проверки", counts["reviews"]),
            field("Последний DeepScan", utc(counts["scanned"])),
        ),
    )
    await display(
        query,
        body,
        keyboard(
            [("DeepScan", f"scan:{chat_id}"), ("Проверка", f"review:{chat_id}:0")],
            [("Инциденты", f"incidents:{chat_id}"), ("Статистика", f"stats:{chat_id}")],
            [("Кампании", f"campaigns:{chat_id}"), ("Журнал", f"journal:{chat_id}")],
            [("Аккаунт для аудита", f"opaccount:{chat_id}")]
            if settings and operator_enabled(settings, chat, query.from_user.id)
            else [],
            [("Добавить администратора", f"adminadd:{chat_id}")]
            if chat["kind"] == "channel"
            else [],
            [("Настройки", f"settings:{chat_id}"), ("Меню", "home")],
        ),
    )


def ui_router() -> Router:
    router = Router(name="private-ui")
    router.message.filter(F.chat.type == "private")
    router.callback_query.filter(F.message.chat.type == "private")

    @router.message(Command("start", "help"))
    async def start(message: Message, db: Database, command: CommandObject):
        await db.write(
            "INSERT INTO users VALUES(:id,:at) ON CONFLICT DO NOTHING",
            id=message.from_user.id,
            at=int(time()),
        )
        view = HELP if command.command == "help" else HOME
        await message.answer(**view.as_kwargs(), reply_markup=MAIN_MENU)

    @router.message(Command("connect"))
    async def connect(message: Message, command: CommandObject, db: Database, bot: Bot):
        await connect_input(message, db, bot, (command.args or "").strip())

    @router.message(Command("raidaudit"))
    async def raid_audit(
        message: Message,
        command: CommandObject,
        db: Database,
        bot: Bot,
        settings: Settings,
    ):
        actor = message.from_user.id
        chat_id = settings.operator_channel_id
        if (
            chat_id is None
            or actor != settings.operator_account_id
            or message.chat.id != actor
        ):
            return
        try:
            chat = await accessible(db, bot, chat_id, actor)
            if operator_enabled(settings, chat, actor):
                await custom_audit(message, chat_id, actor, command.args or "")
        except Denied as issue:
            await message.answer(str(issue))

    @router.message(F.chat_shared)
    async def chat_shared(message: Message, db: Database, bot: Bot):
        await connect_input(message, db, bot, str(message.chat_shared.chat_id))

    @router.message(F.users_shared)
    async def admin_selected(
        message: Message, db: Database, bot: Bot, settings: Settings
    ):
        if message.chat.id != message.from_user.id:
            return
        try:
            selection = message.users_shared
            if len(selection.users) != 1:
                raise Denied("Выберите одного подписчика.")
            if selection.request_id == OPERATOR_PICKER_ID:
                actor, chat_id = message.from_user.id, settings.operator_channel_id
                if chat_id is None or actor != settings.operator_account_id:
                    return
                channel = await accessible(db, bot, chat_id, actor)
                await select_operator_account(
                    message, bot, settings, channel, selection.users[0].user_id
                )
                return
            intent = await prepare_appointment(
                db,
                bot,
                message.from_user.id,
                selection.request_id,
                selection.users[0].user_id,
            )
        except Denied as issue:
            await message.answer(str(issue), reply_markup=ReplyKeyboardRemove())
            return
        if intent.get("already_ready"):
            await message.answer(
                "Этот администратор уже может исключать подписчиков.",
                reply_markup=ReplyKeyboardRemove(),
            )
            return
        await message.answer("Подписчик выбран.", reply_markup=ReplyKeyboardRemove())
        chat_id = intent["chat_id"]
        token = intent["token"]
        preview = screen(
            "profile",
            "Назначить администратора?",
            as_list(
                field("Канал", intent["title"]),
                field(
                    "Аккаунт",
                    f"{intent['name']} ({intent['target']})"
                    if intent["name"]
                    else intent["target"],
                ),
                field("Право", "Исключать и блокировать подписчиков"),
                "Подтверждение действует 3 минуты с момента открытия выбора.",
            ),
        )
        await message.answer(
            **preview.as_kwargs(),
            reply_markup=keyboard(
                [
                    ("Назначить", f"adminok:{chat_id}:{token}"),
                    ("Отмена", f"admincancel:{chat_id}:{token}"),
                ]
            ),
        )

    @router.message(Command("whitelist", "campaign", "revoke", "unban"))
    async def commands(
        message: Message,
        command: CommandObject,
        db: Database,
        bot: Bot,
        moderation: Moderation,
    ):
        parts = (command.args or "").split(maxsplit=4)
        actor = message.from_user.id
        try:
            if not parts:
                raise Denied(COMMANDS_HELP)
            chat = integer(parts[0])
            await accessible(db, bot, chat, actor)
            if (
                command.command == "whitelist"
                and len(parts) == 3
                and parts[2] in {"add", "remove"}
            ):
                user = integer(parts[1], positive=True)
                await require_admin(bot, chat, actor, "can_restrict_members")
                sql = (
                    "INSERT INTO whitelists VALUES(:chat,:user) ON CONFLICT DO NOTHING"
                    if parts[2] == "add"
                    else "DELETE FROM whitelists WHERE chat_id=:chat AND user_id=:user"
                )
                async with db.transaction() as connection:
                    await execute(connection, sql, chat=chat, user=user)
                    if parts[2] == "add":
                        await execute(
                            connection,
                            """
                            UPDATE moderation_confirmations SET consumed_at=:now WHERE chat_id=:chat AND target_id=:user
                            AND action!='unban' AND consumed_at IS NULL
                        """,
                            now=int(time()),
                            chat=chat,
                            user=user,
                        )
                    await execute(
                        connection,
                        """
                        INSERT INTO audit_logs(chat_id,actor_id,action,created_at) VALUES(:chat,:actor,:action,:at)
                    """,
                        chat=chat,
                        actor=actor,
                        action=f"whitelist {parts[2]} {user}",
                        at=int(time()),
                    )
                view = screen("yes", "Белый список обновлён", field("Участник", user))
                await message.answer(**view.as_kwargs())
            elif command.command == "campaign":
                campaign_parts = (command.args or "").split(maxsplit=5)
                if len(campaign_parts) != 6:
                    raise Denied(
                        "/campaign ID_чата ГГГГ-ММ-ДДTчч:мм ГГГГ-ММ-ДДTчч:мм прирост название"
                    )
                campaign_id, link = await create_campaign(
                    db,
                    bot,
                    chat,
                    actor,
                    campaign_parts[1:],
                    message_id=message.message_id,
                )
                view = screen(
                    "channel",
                    f"Кампания №{campaign_id}",
                    Text("Пригласительная ссылка\n", Code(link)),
                )
                await message.answer(**view.as_kwargs())
            elif command.command == "revoke" and len(parts) == 2:
                await revoke_campaign(
                    db, bot, chat, actor, integer(parts[1], positive=True)
                )
                await message.answer(
                    **screen("yes", "Пригласительная ссылка отозвана").as_kwargs()
                )
            elif command.command == "unban" and len(parts) == 2:
                user = integer(parts[1], positive=True)
                intent = await moderation.prepare(chat, actor, "unban", target=user)
                text, markup = confirmation_dialog(chat, intent, "unban")
                await message.answer(**text.as_kwargs(), reply_markup=markup)
            else:
                raise Denied(COMMANDS_HELP)
        except Denied as issue:
            await message.answer(
                **screen("help", "Проверьте команду", str(issue)).as_kwargs()
            )
        except (TelegramForbiddenError, TelegramBadRequest):
            await message.answer(
                **screen(
                    "incident",
                    "Telegram отклонил запрос",
                    "Проверьте права и параметры.",
                ).as_kwargs()
            )

    @router.message(Command("service"))
    async def service(message: Message, db: Database, settings: Settings, scanner):
        if message.from_user.id not in settings.service_admin_ids:
            return
        status = await db.one("""
            SELECT (SELECT count(*) FROM users) AS users,(SELECT count(*) FROM chats WHERE active=1) AS chats,
            (SELECT count(*) FROM scan_jobs WHERE status IN ('queued','running')) AS jobs,
            (SELECT count(*) FROM detected_incidents) AS incidents,
            (SELECT count(*) FROM scan_jobs WHERE status='failed') AS errors
        """)
        connected = bool(scanner.mtproto and scanner.mtproto.client.is_connected())
        view = screen(
            "settings",
            "Состояние сервиса",
            as_list(
                field("SQLite", "доступна"),
                field("MTProto", "подключён" if connected else "отключён"),
                "",
                field("Клиенты", status["users"]),
                field("Чаты", status["chats"]),
                field("Задачи", status["jobs"]),
                field("Инциденты", status["incidents"]),
                field("Ошибки сканирования", status["errors"]),
            ),
        )
        await message.answer(**view.as_kwargs())

    @router.callback_query(F.data)
    async def callbacks(
        query: CallbackQuery,
        db: Database,
        bot: Bot,
        settings: Settings,
        moderation: Moderation,
    ):
        if (
            not isinstance(query.message, Message)
            or query.message.chat.id != query.from_user.id
        ):
            return
        audit_request = query.data.startswith(("opaudit:", "opmembers:", "opreport:"))
        if audit_request:
            await query.answer("Читаю журнал Telegram")
        try:
            await navigate(query, db, bot, settings, moderation)
            if not audit_request:
                await query.answer()
        except Denied as issue:
            if audit_request:
                await query.message.answer(str(issue))
            else:
                await query.answer(str(issue)[:190], show_alert=True)
        except (TelegramForbiddenError, TelegramBadRequest):
            warning = "Telegram отклонил запрос. Проверьте права бота."
            if audit_request:
                await query.message.answer(warning)
            else:
                await query.answer(warning, show_alert=True)

    return router


async def connect_input(message: Message, db: Database, bot: Bot, value: str) -> None:
    try:
        argument = (
            value if value.startswith("@") and len(value) <= 33 else integer(value)
        )
        chat = await bot.get_chat(argument)
        await connect_chat(db, bot, message.from_user.id, chat)
        await message.answer(
            **screen("yes", "Чат подключён", chat.title or str(chat.id)).as_kwargs(),
            reply_markup=ReplyKeyboardRemove(),
        )
        view = screen(
            "scan",
            "Аудит аудитории",
            "В карточке чата можно открыть настройки или запустить DeepScan.",
        )
        await message.answer(
            **view.as_kwargs(),
            reply_markup=keyboard([("Открыть чат", f"chat:{chat.id}")]),
        )
    except (TelegramBadRequest, TelegramForbiddenError):
        await message.answer(
            **screen(
                "incident",
                "Чат недоступен",
                "Добавьте бота администратором и проверьте ID.",
            ).as_kwargs()
        )
    except Denied as issue:
        await message.answer(
            **screen("help", "Подключение чата", str(issue)).as_kwargs()
        )


async def navigate(
    query: CallbackQuery,
    db: Database,
    bot: Bot,
    settings: Settings,
    moderation: Moderation,
) -> None:
    action, *args = query.data.split(":")
    actor = query.from_user.id
    if action == "home":
        await display(query, HOME, MAIN_MENU)
        return
    if action == "help":
        await display(query, HELP, MAIN_MENU)
        return
    if action == "connect":
        view = screen(
            "add",
            "Подключить чат",
            "Сначала добавьте бота администратором, затем выберите канал или группу.",
        )
        await query.message.answer(
            **view.as_kwargs(),
            reply_markup=ReplyKeyboardMarkup(
                resize_keyboard=True,
                one_time_keyboard=True,
                keyboard=[
                    [
                        chat_picker_button(
                            "Выбрать канал",
                            channel=True,
                            request_chat=KeyboardButtonRequestChat(
                                request_id=1, chat_is_channel=True, bot_is_member=True
                            ),
                        ),
                        chat_picker_button(
                            "Выбрать группу",
                            channel=False,
                            request_chat=KeyboardButtonRequestChat(
                                request_id=2, chat_is_channel=False, bot_is_member=True
                            ),
                        ),
                    ]
                ],
            ),
        )
        return
    if action == "list" and len(args) == 2 and args[0] in {"c", "g"}:
        await list_chats(query, db, bot, args[0], integer(args[1]))
        return
    if not args:
        raise Denied("Кнопка устарела. Откройте /start.")
    chat_id = integer(args[0])
    tail = args[1:]
    chat = await accessible(db, bot, chat_id, actor)
    back = [("К чату", f"chat:{chat_id}")]
    if action == "chat":
        await chat_card(query, db, bot, chat, settings)
    elif action in OPERATOR_ACTIONS and not tail:
        await operator_menu(query, settings, chat, actor, action)
    elif action == "adminadd" and not tail:
        request_id = await start_appointment(db, bot, chat_id, actor)
        await query.message.answer(
            "Выберите аккаунт, который уже подписан на этот канал.",
            reply_markup=ReplyKeyboardMarkup(
                resize_keyboard=True,
                one_time_keyboard=True,
                keyboard=[
                    [
                        KeyboardButton(
                            text="Выбрать подписчика",
                            icon_custom_emoji_id=PALETTE["profile"][1],
                            style="primary",
                            request_users=KeyboardButtonRequestUsers(
                                request_id=request_id, user_is_bot=False, max_quantity=1
                            ),
                        )
                    ]
                ],
            ),
        )
    elif action in {"adminok", "admincancel"} and len(tail) == 1:
        if action == "adminok":
            outcome = await appoint_admin(db, bot, chat_id, actor, tail[0])
        else:
            await cancel_appointment(db, chat_id, actor, tail[0])
            outcome = "Назначение отменено."
        await display(
            query, screen("profile", "Администраторы", outcome), keyboard(back)
        )
    elif action == "approve" and len(tail) == 1:
        result = await approve_request(
            db, bot, chat_id, integer(tail[0], positive=True), actor
        )
        await display(
            query, screen("profile", "Заявка на вступление", result), keyboard(back)
        )
    elif action in {
        "scan",
        "newscan",
        "scanjob",
        "pause",
        "resume",
        "cancel",
        "export",
        "clusters",
        "profiles",
        "cluster",
    }:
        await scan_menu(query, db, settings, chat_id, actor, action, tail, back)
    elif action in {"settings", "mode", "toggle", "disconnect", "purge", "cancelpurge"}:
        await settings_menu(query, db, bot, settings, chat, actor, action, tail, back)
    elif action in {"ban", "remove", "unban"}:
        raise Denied("Кнопка устарела. Откройте список проверок или повторите /unban.")
    elif action in {"modconfirm", "modcancel"} and len(tail) == 1:
        if action == "modconfirm":
            result = await moderation.perform(chat_id, actor, tail[0])
        else:
            await moderation.cancel(chat_id, actor, tail[0])
            result = "Подтверждение отменено."
        await display(
            query, screen("journal", "Результат модерации", result), keyboard(back)
        )
    elif action in {"review", "inspect", "prepareban", "prepareremove", "dismiss"}:
        await review_menu(query, db, moderation, chat_id, actor, action, tail, back)
    elif action in {"incidents", "incident", "feedback"}:
        await incidents_menu(query, db, chat_id, actor, action, tail, back)
    else:
        await statistics_menu(query, db, chat_id, action, back)


async def list_chats(
    query: CallbackQuery, db: Database, bot: Bot, kind: str, offset: int
) -> None:
    if offset < 0:
        raise Denied("Некорректная страница.")
    saved = await db.rows(
        """
        SELECT c.id,c.title FROM chats c JOIN chat_admins a ON a.chat_id=c.id
        WHERE a.user_id=:user AND c.active=1 AND (c.kind='channel')=:is_channel
        ORDER BY c.connected_at DESC,c.id LIMIT 9 OFFSET :offset
    """,
        user=query.from_user.id,
        is_channel=kind == "c",
        offset=offset,
    )
    buttons = []
    for row in saved[:8]:
        try:
            await require_admin(bot, row["id"], query.from_user.id)
        except Denied:
            continue
        buttons.append([(row["title"][:48], f"chat:{row['id']}")])
    pages = [("Назад", f"list:{kind}:{max(0, offset - 8)}")] if offset else []
    if len(saved) > 8:
        pages.append(("Далее", f"list:{kind}:{offset + 8}"))
    await display(
        query,
        screen(
            "channel" if kind == "c" else "group",
            "Мои каналы" if kind == "c" else "Мои группы",
            "Выберите чат, чтобы открыть статистику и настройки."
            if buttons
            else "На этой странице нет доступных чатов.",
        ),
        keyboard(*buttons, pages, [("Подключить чат", "connect"), ("Меню", "home")]),
    )


async def scan_menu(query, db, settings, chat, actor, action, tail, back) -> None:
    if action == "newscan":
        if not settings.api_id or not settings.api_hash:
            raise Denied("Для DeepScan задайте API_ID и API_HASH в окружении бота.")
        job = await start_scan(db, chat, actor)
    elif action == "scan":
        latest = await db.one(
            "SELECT id FROM scan_jobs WHERE chat_id=:chat ORDER BY id DESC LIMIT 1",
            chat=chat,
        )
        if not latest:
            await display(
                query,
                screen(
                    "scan",
                    "DeepScan",
                    "Аудитов пока нет. Запустите проверку доступных участников.",
                ),
                keyboard([("Запустить аудит", f"newscan:{chat}")], back),
            )
            return
        job = latest["id"]
    elif len(tail) == 1 or action == "cluster" and len(tail) == 2:
        job = integer(tail[0], positive=True)
    else:
        raise Denied("Укажите аудит.")
    summary = await report(db, chat, job)
    if not summary:
        raise Denied("Аудит не найден в этом чате.")
    if action in {"pause", "resume", "cancel"}:
        await set_scan_state(db, chat, job, actor, action)
        summary = await report(db, chat, job)
    if action == "export":
        if summary["status"] != "done":
            raise Denied("Экспорт доступен после завершения.")
        try:
            path = await asyncio.to_thread(save_report, settings.reports_dir, summary)
            caption = screen(
                "export",
                f"Отчёт DeepScan №{job}",
                "Сводка проверки аудитории в формате CSV.",
            )
            await query.message.answer_document(
                FSInputFile(path),
                **caption.as_kwargs(
                    text_key="caption", entities_key="caption_entities"
                ),
            )
        except OSError as issue:
            raise Denied(
                "Не удалось прочитать или записать CSV в /app/data/reports."
            ) from issue
        return
    if action in {"clusters", "profiles"}:
        cluster_buttons = []
        if action == "clusters":
            records = await db.rows(
                """
                SELECT id,bucket,size,suspicious FROM detection_clusters WHERE job_id=:job ORDER BY size DESC LIMIT 15
            """,
                job=job,
            )
            lines = (
                ["Выберите временное окно, чтобы посмотреть основание для проверки."]
                if records
                else []
            )
            cluster_buttons = [
                [
                    (
                        f"{utc(r['bucket'])} · {r['suspicious']} из {r['size']}",
                        f"cluster:{chat}:{job}:{r['id']}",
                    )
                ]
                for r in records
            ]
        else:
            records = await db.rows(
                """
                SELECT user_id,reasons FROM scan_members WHERE job_id=:job AND assessment IN ('review','deleted')
                ORDER BY assessment DESC,user_id LIMIT 20
            """,
                job=job,
            )
            lines = [
                f"{r['user_id']} · {', '.join(json.loads(r['reasons']))}"
                for r in records
            ]
        await display(
            query,
            screen(
                "group" if action == "clusters" else "profile",
                "Кластеры DeepScan" if action == "clusters" else "Профили DeepScan",
                "\n".join(lines) or "Записей нет.",
            ),
            keyboard(*cluster_buttons, [("К отчёту", f"scanjob:{chat}:{job}")], back),
        )
        return
    if action == "cluster":
        cluster = await db.one(
            "SELECT * FROM detection_clusters WHERE job_id=:job AND id=:id",
            job=job,
            id=integer(tail[-1], positive=True),
        )
        if cluster is None:
            raise Denied("Временная группа не найдена в этом аудите.")
        records = await db.rows(
            """
            SELECT user_id,reasons FROM scan_members WHERE job_id=:job AND assessment='review'
            AND joined_at>=:start AND joined_at<:start+300 ORDER BY user_id LIMIT 20
        """,
            job=job,
            start=cluster["bucket"],
        )
        body = [
            field("Начало окна", utc(cluster["bucket"])),
            field("Вступлений за 5 минут", cluster["size"]),
            field("Требуют проверки", cluster["suspicious"]),
            field("Показано", len(records)),
            "",
        ]
        body.extend(
            f"{r['user_id']} · {', '.join(json.loads(r['reasons']))}" for r in records
        )
        await display(
            query,
            screen("group", "Временной кластер", as_list(*body)),
            keyboard([("К группам", f"clusters:{chat}:{job}")], back),
        )
        return
    controls = [("Обновить", f"scanjob:{chat}:{job}")]
    state = summary["status"]
    if state in {"queued", "running"}:
        controls.append(("Пауза", f"pause:{chat}:{job}"))
    if state in {"paused", "failed"}:
        controls.append(("Продолжить", f"resume:{chat}:{job}"))
    if state in {"queued", "running", "paused"}:
        controls.append(("Отменить", f"cancel:{chat}:{job}"))
    exports = []
    if state == "done":
        exports = [
            ("CSV", f"export:{chat}:{job}"),
            ("Кластеры", f"clusters:{chat}:{job}"),
            ("Профили", f"profiles:{chat}:{job}"),
        ]
    new = (
        [("Новый аудит", f"newscan:{chat}")]
        if state in {"done", "failed", "cancelled"}
        else []
    )
    await display(query, summary_text(summary), keyboard(controls, exports, new, back))


async def settings_menu(
    query, db, bot, settings, chat, actor, action, tail, back
) -> None:
    chat_id = chat["id"]
    if action == "disconnect":
        token = await prepare_disconnect(db, bot, chat_id, actor)
        await display(
            query,
            screen(
                "no",
                "Отключить чат и удалить данные?",
                as_list(
                    field("Чат", f"{chat['title']} ({chat_id})"),
                    "",
                    "История, настройки и отчёты этого чата будут удалены. Подтверждение действует 3 минуты.",
                ),
            ),
            keyboard(
                [
                    ("Отключить и удалить", f"purge:{chat_id}:{token}"),
                    ("Отмена", f"cancelpurge:{chat_id}:{token}"),
                ]
            ),
        )
        return
    if action in {"purge", "cancelpurge"}:
        if len(tail) != 1:
            raise Denied("Кнопка устарела. Заново откройте настройки чата.")
        if action == "cancelpurge":
            await cancel_disconnect(db, chat_id, actor, tail[0])
            await display(query, screen("close", "Отключение отменено"), keyboard(back))
            return
        result = await disconnect_chat(
            db, bot, chat_id, actor, tail[0], settings.reports_dir
        )
        text = ["Записи чата удалены из SQLite."]
        if result.reports_removed:
            text.append("CSV-отчёты удалены.")
        else:
            text.append("Удаление оставшихся CSV будет повторено при уборке.")
        if not result.left_chat:
            text.append("Проверьте в Telegram, вышел ли бот из чата.")
        await display(query, screen("yes", "Чат отключён", as_list(*text)), MAIN_MENU)
        return
    if action in {"mode", "toggle"}:
        if action == "mode" and len(tail) == 1 and tail[0] in MODES:
            if tail[0] == "safe":
                await require_admin(bot, chat_id, actor, "can_restrict_members")
            sql = "UPDATE chat_settings SET mode=:value WHERE chat_id=:chat"
            value = tail[0]
            audit = f"mode {value}"
        elif action == "toggle" and len(tail) == 1 and tail[0] in {"0", "1"}:
            sql = "UPDATE chat_settings SET paused=:value WHERE chat_id=:chat"
            value = int(tail[0])
            audit = "paused" if value else "resumed"
        else:
            raise Denied("Режим неизвестен.")
        async with db.transaction() as connection:
            await execute(connection, sql, chat=chat_id, value=value)
            if action == "toggle" and value == 1:
                await invalidate_chat_reviews(connection, chat_id)
            else:
                await execute(
                    connection,
                    """
                    UPDATE moderation_confirmations SET consumed_at=:now WHERE chat_id=:chat AND action!='unban'
                    AND consumed_at IS NULL
                """,
                    now=int(time()),
                    chat=chat_id,
                )
            await execute(
                connection,
                """
                INSERT INTO audit_logs(chat_id,actor_id,action,created_at) VALUES(:chat,:actor,:action,:at)
            """,
                chat=chat_id,
                actor=actor,
                action=audit,
                at=int(time()),
            )
        await chat_card(
            query, db, bot, await accessible(db, bot, chat_id, actor), settings
        )
        return
    mode_buttons = [
        [(label, f"mode:{chat_id}:{mode}")] for mode, label in MODES.items()
    ]
    controls = (
        [("Возобновить защиту", f"toggle:{chat_id}:0")]
        if chat["paused"]
        else [("Приостановить защиту", f"toggle:{chat_id}:1")]
    )
    await display(
        query,
        screen(
            "settings",
            "Настройки защиты",
            as_list(
                field("Текущий режим", MODES[chat["mode"]]),
                "",
                Bold("Белый список"),
                Code(f"/whitelist {chat_id} ID_участника add|remove"),
            ),
        ),
        keyboard(
            *mode_buttons, controls, [("Отключить чат", f"disconnect:{chat_id}")], back
        ),
    )


async def review_menu(query, db, moderation, chat, actor, action, tail, back) -> None:
    if action == "review" and len(tail) == 1:
        before = integer(tail[0])
        records = await db.rows(
            """
            SELECT id,user_id,account_risk FROM risk_assessments WHERE chat_id=:chat AND action='review'
            AND (:before=0 OR id<:before) ORDER BY id DESC LIMIT 9
        """,
            chat=chat,
            before=before,
        )
        buttons = [
            [
                (
                    f"{r['user_id']} · риск {r['account_risk']}/100",
                    f"inspect:{chat}:{r['id']}",
                )
            ]
            for r in records[:8]
        ]
        if len(records) > 8:
            buttons.append([("Далее", f"review:{chat}:{records[7]['id']}")])
        join_requests = await db.rows(
            """
            SELECT id,user_id FROM join_challenges WHERE chat_id=:chat AND status='verified'
            AND expires_at>:now
            ORDER BY id DESC LIMIT 5
        """,
            chat=chat,
            now=int(time()),
        )
        buttons.extend(
            [
                [(f"Принять заявку {r['user_id']}", f"approve:{chat}:{r['id']}")]
                for r in join_requests
            ]
        )
        await display(
            query,
            screen(
                "review",
                "Ручная проверка",
                "Выберите запись, чтобы открыть подробности."
                if buttons
                else "Сейчас нет записей и заявок, требующих проверки.",
            ),
            keyboard(*buttons, back),
        )
        return
    if len(tail) != 1:
        raise Denied("Запись не указана.")
    review_id = integer(tail[0], positive=True)
    entry = await db.one(
        """SELECT r.*,c.kind FROM risk_assessments r JOIN chats c ON c.id=r.chat_id
           WHERE r.id=:id AND r.chat_id=:chat""",
        id=review_id,
        chat=chat,
    )
    if not entry:
        raise Denied("Запись не найдена в этом чате.")
    if action in {"prepareban", "prepareremove"}:
        requested = "ban" if action == "prepareban" else "remove"
        intent = await moderation.prepare(chat, actor, requested, review_id=review_id)
        text, markup = confirmation_dialog(chat, intent, requested)
        await display(query, text, markup)
        return
    if action == "dismiss":
        await db.write(
            """
            UPDATE risk_assessments SET action='dismissed' WHERE id=:id AND chat_id=:chat AND action='review'
        """,
            chat=chat,
            id=review_id,
        )
        await display(
            query,
            screen("yes", "Запись закрыта"),
            keyboard([("К проверкам", f"review:{chat}:0")], back),
        )
        return
    reasons = ", ".join(json.loads(entry["evidence"]))
    buttons = []
    if moderation.review_actionable(entry, int(time())):
        buttons.append(("Рассмотреть блокировку", f"prepareban:{chat}:{review_id}"))
        if entry["kind"] in {"supergroup", "channel"}:
            buttons.append(
                ("Рассмотреть исключение", f"prepareremove:{chat}:{review_id}")
            )
    dismiss = (
        [("Закрыть проверку", f"dismiss:{chat}:{review_id}")]
        if entry["action"] == "review"
        else []
    )
    markup = keyboard(buttons, dismiss, back)
    add_source_button(markup, chat, entry["kind"], entry["source_message_id"])
    await display(
        query,
        screen(
            "review",
            "Карточка проверки",
            as_list(
                field("Участник", entry["user_id"]),
                field("Получено", utc(entry["created_at"])),
                field("Сообщение", entry["source_message_id"] or "—"),
                field("Методика", entry["algorithm"]),
                "",
                Bold("Причина сигнала"),
                reasons,
            ),
        ),
        markup,
    )


async def incidents_menu(query, db, chat, actor, action, tail, back) -> None:
    if action == "incidents":
        records = await db.rows(
            """
            SELECT * FROM detected_incidents WHERE chat_id=:chat ORDER BY id DESC LIMIT 10
        """,
            chat=chat,
        )
        buttons = [
            [(f"№{r['id']} · {utc(r['created_at'])}", f"incident:{chat}:{r['id']}")]
            for r in records
        ]
        await display(
            query,
            screen(
                "incident",
                "Последние инциденты",
                "Выберите событие, чтобы открыть карточку."
                if records
                else "Инцидентов пока нет.",
            ),
            keyboard(*buttons, back),
        )
        return
    if not tail:
        raise Denied("Инцидент не указан.")
    ident = integer(tail[0], positive=True)
    incident = await db.one(
        "SELECT * FROM detected_incidents WHERE id=:id AND chat_id=:chat",
        id=ident,
        chat=chat,
    )
    if not incident:
        raise Denied("Инцидент не найден.")
    if action == "feedback" and len(tail) == 2 and tail[1] in INCIDENT_LABELS:
        label = tail[1]
        async with db.transaction() as connection:
            await execute(
                connection,
                """
                INSERT INTO feedback_labels(chat_id,scope,subject_id,label,actor_id,created_at)
                VALUES(:chat,'incident',:id,:label,:actor,:at)
                ON CONFLICT(chat_id,scope,subject_id,actor_id) DO UPDATE SET label=excluded.label,created_at=excluded.created_at
            """,
                chat=chat,
                id=ident,
                label=label,
                actor=actor,
                at=int(time()),
            )
            await execute(
                connection,
                "UPDATE detected_incidents SET status=:label WHERE id=:id",
                label=label,
                id=ident,
            )
        incident["status"] = label
    title = {
        "traffic": "Аномалия вступлений",
        "behavior": "Поведение для проверки",
        "safety": "Исторический лимит автоблокировок",
    }.get(incident["kind"], "Инцидент")
    text = screen(
        "incident",
        f"{title} №{ident}",
        as_list(
            field("Обнаружено", utc(incident["created_at"])),
            field("Окно наблюдения", f"{incident['window_seconds']} с"),
            field("Наблюдений", incident["observed"]),
            field("Статус", INCIDENT_LABELS.get(incident["status"], "Ожидает оценки")),
        ),
    )
    await display(
        query,
        text,
        keyboard(
            [
                ("Это реклама", f"feedback:{chat}:{ident}:advertising"),
                ("Подтвердить", f"feedback:{chat}:{ident}:attack"),
            ],
            [
                ("Естественный прирост", f"feedback:{chat}:{ident}:natural"),
                ("Проверить аккаунты", f"review:{chat}:0"),
            ],
            back,
        ),
    )


async def statistics_menu(query, db, chat, action, back) -> None:
    if action == "stats":
        counts = await db.rows(
            """
            SELECT kind,count(*) AS total FROM member_events WHERE chat_id=:chat AND happened_at>:at
            GROUP BY kind
        """,
            chat=chat,
            at=int(time()) - 86400,
        )
        by_kind = {r["kind"]: r["total"] for r in counts}
        body = screen(
            "stats",
            "Активность за 24 часа",
            as_list(
                field("Вступления", by_kind.get("join", 0)),
                field("Выходы", by_kind.get("leave", 0)),
                field("Заявки", by_kind.get("request", 0)),
            ),
        )
    elif action == "journal":
        entries = await db.rows(
            """
            SELECT created_at,action,user_id,status FROM moderation_actions WHERE chat_id=:chat
            UNION ALL SELECT created_at,action,NULL,'audit' FROM audit_logs WHERE chat_id=:chat
            ORDER BY created_at DESC LIMIT 14
        """,
            chat=chat,
        )
        actions = {
            "ban": "Блокировка",
            "remove": "Исключение",
            "unban": "Снятие блокировки",
            "connected": "Чат подключён",
            "paused": "Защита приостановлена",
            "resumed": "Защита возобновлена",
        }
        statuses = {
            "done": "выполнено",
            "failed": "отклонено",
            "pending": "в процессе",
            "unknown": "результат неизвестен",
            "partially_done": "выполнено частично",
        }
        lines = []
        for entry in entries:
            action, status = entry["action"], entry["status"]
            description = actions.get(action, action)
            if action.startswith("mode "):
                description = "Режим · " + MODES.get(action[5:], action[5:])
            elif action.startswith("whitelist "):
                _, change, ident = action.split(maxsplit=2)
                description = f"Белый список · {'добавлен' if change == 'add' else 'исключён'} {ident}"
            details = f"{utc(entry['created_at'])}"
            if status != "audit":
                details += f" · {entry['user_id']} · {statuses.get(status, status)}"
            lines.append(Text(Bold(description), "\n", details))
        body = screen(
            "journal",
            "Журнал действий",
            as_list(*lines, sep="\n\n") if lines else "Журнал пока пуст.",
        )
    elif action == "campaigns":
        records = await campaigns(db, chat)
        lines = [
            Text(
                Bold(f"№{r['id']} · {r['name']}"),
                f"\n{utc(r['starts_at'])} — {utc(r['ends_at'])}\n"
                f"План · {r['expected_growth']}  Вступления · {r['joins']}  Выходы · {r['leaves']}  Инциденты · {r['incidents']}",
            )
            for r in records
        ]
        if not lines:
            lines.append("Рекламных кампаний пока нет.")
        lines.append(
            as_list(
                Bold("Управление кампаниями"),
                Code(f"/campaign {chat} начало конец прирост название"),
                Code(f"/revoke {chat} ID_кампании"),
            )
        )
        body = screen("channel", "Рекламные кампании", as_list(*lines, sep="\n\n"))
    else:
        raise Denied("Кнопка устарела. Откройте /start.")
    await display(query, body, keyboard(back))
