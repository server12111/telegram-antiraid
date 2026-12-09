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
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    KeyboardButtonRequestChat,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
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
from app.scans import REPORT_FIELDS, report, save_report, set_scan_state, start_scan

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


def keyboard(*groups: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=label, callback_data=payload)
                for label, payload in group
            ]
            for group in groups
            if group
        ]
    )


def add_source_button(
    markup: InlineKeyboardMarkup, chat: int, kind: str, message_id: int | None
) -> None:
    if message_id and kind == "supergroup" and chat < -(10**12):
        markup.inline_keyboard.insert(
            0,
            [
                InlineKeyboardButton(
                    text="Открыть исходное сообщение",
                    url=f"https://t.me/c/{-chat - 10**12}/{message_id}",
                )
            ],
        )


def confirmation_dialog(
    chat: int, intent: dict, action: str
) -> tuple[str, InlineKeyboardMarkup]:
    labels = {
        "ban": ("Бессрочно заблокировать", "Заблокировать"),
        "remove": (
            "Исключить с возможностью вступить снова через 5 минут",
            "Исключить",
        ),
        "unban": ("Снять блокировку", "Снять блокировку"),
    }
    title, button = labels[action]
    text = (
        f"{title}?\nЧат: {intent['chat_title']} ({chat})\nУчастник: {intent['target']}"
    )
    if intent["target_name"]:
        text += f" · {intent['target_name']}"
    if action != "unban":
        text += "\nПодтвердите действие только после проверки исходного сообщения и его автора."
        if intent["chat_kind"] in {"supergroup", "channel"}:
            text += "\nTelegram может удалить сообщения этого участника."
    text += "\nПодтверждение действует 3 минуты."
    markup = keyboard(
        [
            (button, f"modconfirm:{chat}:{intent['token']}"),
            ("Отмена", f"modcancel:{chat}:{intent['token']}"),
        ]
    )
    add_source_button(markup, chat, intent["chat_kind"], intent["source_message_id"])
    return text, markup


MAIN_MENU = keyboard(
    [("Мои каналы", "list:c:0"), ("Мои группы", "list:g:0")],
    [("Подключить чат", "connect"), ("Помощь", "help")],
)
HELP = (
    "Добавьте бота администратором. Если чат не появился, воспользуйтесь кнопкой подключения или "
    "/connect @username либо /connect ID. Все команды управления отправляйте боту в личные сообщения.\n\n"
    "DeepScan анализирует доступную аудиторию. Список и даты вступления могут быть неполными.\n"
    "Команды: /whitelist ID_чата ID_участника add|remove, /campaign ID_чата начало конец прирост название, "
    "/revoke ID_чата ID_кампании, /unban ID_чата ID_участника. Даты кампаний указывайте в UTC."
)


def utc(value: int | None) -> str:
    return (
        datetime.fromtimestamp(value, UTC).strftime("%d.%m.%Y %H:%M UTC")
        if value is not None
        else "—"
    )


def summary_text(summary: dict) -> str:
    expected = summary["expected_count"]
    coverage = (
        f"{min(100, 100 * summary['checked'] / expected):.1f}%"
        if expected
        else "неизвестна"
    )
    lines = [f"DeepScan №{summary['id']} · {SCAN_STATES[summary['status']]}"]
    for key, label in REPORT_FIELDS.items():
        lines.append(f"{label}: {summary[key] if summary[key] is not None else '—'}")
    lines += [
        f"Оценка полноты по проверенным профилям: {coverage}",
        "Фактически удалено аудитом: 0",
    ]
    if summary["error"]:
        lines.append(summary["error"])
    return "\n".join(lines)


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
    query: CallbackQuery, body: str, markup: InlineKeyboardMarkup
) -> None:
    try:
        await query.message.edit_text(body, reply_markup=markup)
    except TelegramBadRequest as issue:
        if "message is not modified" not in str(issue).lower():
            raise


async def chat_card(query: CallbackQuery, db: Database, bot: Bot, chat: dict) -> None:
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
    body = (
        f"{chat['title']}\nID: {chat_id}\nУчастников: {size}\nЗащита: {state}\n"
        f"Режим: {MODES[chat['mode']]}\nПодключён: {utc(chat['connected_at'])}\n"
        f"Инцидентов: {counts['incidents']} · В журнале блокировок: {counts['bans']}\n"
        f"Записей для проверки: {counts['reviews']}\nПоследний завершённый аудит: {utc(counts['scanned'])}"
    )
    await display(
        query,
        body,
        keyboard(
            [("DeepScan", f"scan:{chat_id}"), ("Проверка", f"review:{chat_id}:0")],
            [("Инциденты", f"incidents:{chat_id}"), ("Статистика", f"stats:{chat_id}")],
            [("Кампании", f"campaigns:{chat_id}"), ("Журнал", f"journal:{chat_id}")],
            [("Настройки", f"settings:{chat_id}"), ("Меню", "home")],
        ),
    )


def ui_router() -> Router:
    router = Router(name="private-ui")
    router.message.filter(F.chat.type == "private")
    router.callback_query.filter(F.message.chat.type == "private")

    @router.message(Command("start", "help"))
    async def start(message: Message, db: Database):
        await db.write(
            "INSERT INTO users VALUES(:id,:at) ON CONFLICT DO NOTHING",
            id=message.from_user.id,
            at=int(time()),
        )
        await message.answer(
            "AntiRaid защищает ваши каналы и группы.\n" + HELP, reply_markup=MAIN_MENU
        )

    @router.message(Command("connect"))
    async def connect(message: Message, command: CommandObject, db: Database, bot: Bot):
        await connect_input(message, db, bot, (command.args or "").strip())

    @router.message(F.chat_shared)
    async def chat_shared(message: Message, db: Database, bot: Bot):
        await connect_input(message, db, bot, str(message.chat_shared.chat_id))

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
                raise Denied(HELP)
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
                await message.answer("Белый список обновлён.")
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
                await message.answer(f"Кампания №{campaign_id}\nСсылка: {link}")
            elif command.command == "revoke" and len(parts) == 2:
                await revoke_campaign(
                    db, bot, chat, actor, integer(parts[1], positive=True)
                )
                await message.answer("Пригласительная ссылка отозвана.")
            elif command.command == "unban" and len(parts) == 2:
                user = integer(parts[1], positive=True)
                intent = await moderation.prepare(chat, actor, "unban", target=user)
                text, markup = confirmation_dialog(chat, intent, "unban")
                await message.answer(text, reply_markup=markup)
            else:
                raise Denied(HELP)
        except Denied as issue:
            await message.answer(str(issue))
        except (TelegramForbiddenError, TelegramBadRequest):
            await message.answer(
                "Telegram отклонил запрос. Проверьте права и параметры."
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
        await message.answer(
            f"SQLite: доступна\nMTProto подключён: {'да' if connected else 'нет'}\n"
            f"Клиенты: {status['users']} · Чаты: {status['chats']} · Задачи: {status['jobs']}\n"
            f"Инциденты: {status['incidents']} · Ошибки сканирования: {status['errors']}"
        )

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
        try:
            await navigate(query, db, bot, settings, moderation)
            await query.answer()
        except Denied as issue:
            await query.answer(str(issue)[:190], show_alert=True)
        except (TelegramForbiddenError, TelegramBadRequest):
            await query.answer(
                "Telegram отклонил запрос. Проверьте права бота.", show_alert=True
            )

    return router


async def connect_input(message: Message, db: Database, bot: Bot, value: str) -> None:
    try:
        argument = (
            value if value.startswith("@") and len(value) <= 33 else integer(value)
        )
        chat = await bot.get_chat(argument)
        await connect_chat(db, bot, message.from_user.id, chat)
        await message.answer(
            f"Подключён чат «{chat.title}».", reply_markup=ReplyKeyboardRemove()
        )
        await message.answer(
            "Откройте настройки или запустите проверку аудитории.",
            reply_markup=keyboard([("Открыть чат", f"chat:{chat.id}")]),
        )
    except (TelegramBadRequest, TelegramForbiddenError):
        await message.answer(
            "Чат недоступен. Добавьте бота администратором и проверьте ID."
        )
    except Denied as issue:
        await message.answer(str(issue))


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
        await display(query, "AntiRaid", MAIN_MENU)
        return
    if action == "help":
        await display(query, HELP, MAIN_MENU)
        return
    if action == "connect":
        await query.message.answer(
            "Сначала добавьте бота администратором, затем выберите чат.",
            reply_markup=ReplyKeyboardMarkup(
                resize_keyboard=True,
                one_time_keyboard=True,
                keyboard=[
                    [
                        KeyboardButton(
                            text="Выбрать канал",
                            request_chat=KeyboardButtonRequestChat(
                                request_id=1, chat_is_channel=True, bot_is_member=True
                            ),
                        ),
                        KeyboardButton(
                            text="Выбрать группу",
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
        await chat_card(query, db, bot, chat)
    elif action == "approve" and len(tail) == 1:
        result = await approve_request(
            db, bot, chat_id, integer(tail[0], positive=True), actor
        )
        await display(query, result, keyboard(back))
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
        await display(query, result, keyboard(back))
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
        "Мои каналы" if kind == "c" else "Мои группы",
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
                "DeepScan ещё не запускался.",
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
            await query.message.answer_document(FSInputFile(path))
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
            lines = ["Временные группы для проверки"] if records else []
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
            "\n".join(lines) or "Записей нет.",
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
            f"{utc(cluster['bucket'])} · {cluster['size']} вступлений за 5 минут",
            f"Требуют проверки: {cluster['suspicious']}. Показано: {len(records)}.",
        ]
        body.extend(
            f"{r['user_id']} · {', '.join(json.loads(r['reasons']))}" for r in records
        )
        await display(
            query,
            "\n".join(body),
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
            f"Отключить «{chat['title']}» ({chat_id}) и удалить историю, настройки и отчёты?\n"
            "Подтверждение действует 3 минуты.",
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
            await display(query, "Отключение отменено.", keyboard(back))
            return
        result = await disconnect_chat(
            db, bot, chat_id, actor, tail[0], settings.reports_dir
        )
        text = "Чат отключён. Записи удалены из SQLite."
        if result.reports_removed:
            text += " CSV-отчёты удалены."
        else:
            text += " Удаление оставшихся CSV будет повторено при уборке."
        if not result.left_chat:
            text += " Проверьте в Telegram, вышел ли бот из чата."
        await display(query, text, MAIN_MENU)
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
        await chat_card(query, db, bot, await accessible(db, bot, chat_id, actor))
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
        f"Текущий режим: {MODES[chat['mode']]}\nБелый список: /whitelist {chat_id} ID_участника add|remove",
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
            "Записи для ручной проверки"
            if buttons
            else "Записей для ручной проверки нет.",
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
            "Запись закрыта.",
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
        f"Участник: {entry['user_id']}\n{utc(entry['created_at'])}\n{reasons}\n"
        f"Сообщение: {entry['source_message_id'] or '—'} · Методика: {entry['algorithm']}",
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
            "Последние инциденты" if records else "Инцидентов нет.",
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
    text = (
        f"{title} №{ident}\n{utc(incident['created_at'])}\nОкно: {incident['window_seconds']} с\n"
        f"Наблюдений: {incident['observed']}\nСтатус: {INCIDENT_LABELS.get(incident['status'], 'Ожидает оценки')}"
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
        body = (
            f"События за 24 часа\nВступления: {by_kind.get('join', 0)}\nВыходы: {by_kind.get('leave', 0)}\n"
            f"Заявки: {by_kind.get('request', 0)}"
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
        body = (
            "\n".join(
                f"{utc(r['created_at'])} · {r['action']} · {r['user_id'] or '—'} · {r['status']}"
                for r in entries
            )
            or "Журнал пуст."
        )
    elif action == "campaigns":
        records = await campaigns(db, chat)
        lines = [
            f"№{r['id']} {r['name']} · {utc(r['starts_at'])} — {utc(r['ends_at'])}\n"
            f"План: {r['expected_growth']} · Вступлений: {r['joins']} · Выходов: {r['leaves']} · Инцидентов: {r['incidents']}"
            for r in records
        ]
        lines.append(
            f"/campaign {chat} начало конец прирост название\n/revoke {chat} ID_кампании"
        )
        body = "\n\n".join(lines)
    else:
        raise Denied("Кнопка устарела. Откройте /start.")
    await display(query, body, keyboard(back))
