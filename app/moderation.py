from secrets import token_urlsafe
from time import time

from aiogram.exceptions import (
    ClientDecodeError,
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)

from app.chats import ADMINS, Denied, member_present, require_admin
from app.config import Settings
from app.database import Database, execute, rows
from app.detection import DAY, blocked_host

CONFIRMATION_SECONDS = 180
REMOVAL_SECONDS = 300
REVIEW_MODES = {"safe", "intelligent", "advertising"}


class Moderation:
    def __init__(self, db: Database, bot, settings: Settings) -> None:
        self.db = db
        self.bot = bot
        self.settings = settings

    def review_actionable(self, review: dict, now: int) -> bool:
        domain = review["source_domain"]
        return (
            review["action"] == "review"
            and bool(review["source_message_id"])
            and 0 <= now - review["created_at"] <= DAY
            and bool(domain and blocked_host(domain, self.settings.blocked_domains))
        )

    async def prepare(
        self,
        chat: int,
        actor: int,
        action: str,
        *,
        review_id: int | None = None,
        target: int | None = None,
    ) -> dict:
        if not actor or action not in {"ban", "remove", "unban"}:
            raise Denied("Для действия требуется подтверждение администратора.")
        await self._check_permissions(chat, actor)
        token = token_urlsafe(18)
        source_message_id = None
        async with self.db.transaction() as connection:
            now = int(time())
            if action == "unban":
                if review_id is not None or not target:
                    raise Denied("Укажите участника для снятия блокировки.")
            else:
                review = await self._get_review(connection, chat, review_id, now)
                target = review["user_id"]
                source_message_id = review["source_message_id"]
            state = await self._check_state(connection, chat, target, action)
            await execute(
                connection,
                """
                UPDATE moderation_confirmations SET consumed_at=:now WHERE chat_id=:chat AND actor_id=:actor
                AND consumed_at IS NULL
            """,
                now=now,
                chat=chat,
                actor=actor,
            )
            await execute(
                connection,
                """
                INSERT INTO moderation_confirmations(token,chat_id,target_id,actor_id,action,review_id,expires_at)
                VALUES(:token,:chat,:target,:actor,:action,:review,:expires)
            """,
                token=token,
                chat=chat,
                target=target,
                actor=actor,
                action=action,
                review=review_id,
                expires=now + CONFIRMATION_SECONDS,
            )
        try:
            member = await self._get_target(chat, target)
        except Denied:
            await self.cancel(chat, actor, token)
            raise
        name = " ".join(
            filter(
                None,
                (
                    getattr(member.user, "first_name", None),
                    getattr(member.user, "last_name", None),
                ),
            )
        )
        return {
            "token": token,
            "target": target,
            "target_name": "".join(
                character
                for character in " ".join(name.split())
                if character.isprintable()
            )[:80],
            "chat_title": state["title"],
            "chat_kind": state["kind"],
            "source_message_id": source_message_id,
        }

    async def cancel(self, chat: int, actor: int, token: str) -> None:
        await self.db.write(
            """
            UPDATE moderation_confirmations SET consumed_at=:now WHERE chat_id=:chat AND actor_id=:actor
            AND token=:token AND consumed_at IS NULL
        """,
            now=int(time()),
            chat=chat,
            actor=actor,
            token=token,
        )

    async def perform(self, chat: int, actor: int, token: str) -> str:
        intent = await self.db.one(
            """
            SELECT * FROM moderation_confirmations WHERE token=:token AND chat_id=:chat AND actor_id=:actor
            AND consumed_at IS NULL AND expires_at>:now
        """,
            token=token,
            chat=chat,
            actor=actor,
            now=int(time()),
        )
        if not intent:
            raise Denied("Подтверждение истекло, отменено или уже использовано.")
        action = intent["action"]
        target_id = intent["target_id"]
        try:
            await self._check_permissions(chat, actor)
            target = await self._get_target(chat, target_id)
            if action == "unban" and target.status != "kicked":
                raise Denied("Участник не заблокирован.")
            if action != "unban" and not member_present(target):
                raise Denied("Участник уже покинул чат или заблокирован.")
            action_id = await self._reserve(intent)
        except Denied:
            await self.cancel(chat, actor, token)
            raise

        status = "unknown"
        try:
            if action == "unban":
                changed = await self.bot.unban_chat_member(
                    chat, target_id, only_if_banned=True
                )
            elif action == "remove":
                changed = await self.bot.ban_chat_member(
                    chat, target_id, until_date=int(time()) + REMOVAL_SECONDS
                )
            else:
                changed = await self.bot.ban_chat_member(
                    chat, target_id, revoke_messages=False
                )
            status = "done" if changed else "failed"
        except (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter):
            status = "failed"
        except (TelegramAPIError, ClientDecodeError, OSError, TimeoutError):
            pass
        finally:
            await self.db.write(
                """
                UPDATE moderation_actions SET status=:status,finished_at=:now WHERE id=:id
            """,
                id=action_id,
                status=status,
                now=int(time()),
            )

        messages = {
            "done": "Действие выполнено и записано в журнал.",
            "failed": "Telegram отклонил действие. См. журнал.",
            "unknown": "Результат неизвестен. Проверьте статус участника в Telegram и журнал.",
        }
        return messages[status]

    async def _check_permissions(self, chat: int, actor: int) -> None:
        try:
            await require_admin(self.bot, chat, actor, "can_restrict_members")
        except (TelegramAPIError, ClientDecodeError, OSError, TimeoutError) as issue:
            raise Denied("Telegram не подтвердил права. Действие отменено.") from issue

    async def _get_target(self, chat: int, target_id: int):
        try:
            target = await self.bot.get_chat_member(chat, target_id)
        except (TelegramAPIError, ClientDecodeError, OSError, TimeoutError) as issue:
            raise Denied(
                "Telegram не подтвердил статус участника. Действие отменено."
            ) from issue
        if target.user.id != target_id or target.user.is_bot or target.status in ADMINS:
            raise Denied("Статус участника не позволяет выполнить это действие.")
        return target

    async def _get_review(
        self, connection, chat: int, review_id: int | None, now: int
    ) -> dict:
        review = await rows(
            connection,
            """
            SELECT r.* FROM risk_assessments r WHERE r.chat_id=:chat AND r.id=:review
            AND NOT EXISTS (SELECT 1 FROM member_events e WHERE e.chat_id=r.chat_id AND e.user_id=r.user_id
                AND e.kind IN ('join','leave') AND e.happened_at>=r.created_at)
        """,
            chat=chat,
            review=review_id,
        )
        if not review or not self.review_actionable(review[0], now):
            raise Denied(
                "Исходное сообщение или статус проверки изменились. Откройте список проверок."
            )
        return review[0]

    async def _check_state(
        self, connection, chat: int, target: int, action: str
    ) -> dict:
        state = await rows(
            connection,
            """
            SELECT c.kind,c.title,s.mode,s.paused,
            EXISTS(SELECT 1 FROM whitelists WHERE chat_id=c.id AND user_id=:target) AS protected
            FROM chats c JOIN chat_settings s ON s.chat_id=c.id WHERE c.id=:chat AND c.active=1
        """,
            chat=chat,
            target=target,
        )
        if not state:
            raise Denied("Чат отключён.")
        state = state[0]
        if state["kind"] == "group" and action in {"remove", "unban"}:
            raise Denied("Для этого действия нужна супергруппа или канал.")
        if action != "unban" and (
            state["protected"] or state["paused"] or state["mode"] not in REVIEW_MODES
        ):
            raise Denied("Действие остановлено настройками защиты или белым списком.")
        return state

    async def _reserve(self, intent: dict) -> int:
        chat, actor, target, action = (
            intent[key] for key in ("chat_id", "actor_id", "target_id", "action")
        )
        review_id = intent["review_id"]
        async with self.db.transaction() as connection:
            now = int(time())
            await self._check_state(connection, chat, target, action)
            if action == "unban":
                action_key = f"unban:{intent['token']}"
                reason = "Снятие блокировки по подтверждению администратора"
            else:
                review = await self._get_review(connection, chat, review_id, now)
                if review["user_id"] != target:
                    raise Denied(
                        "Участник в записи изменился. Откройте список проверок."
                    )
                action_key = f"confirmed:{chat}:{review_id}"
                reason = (
                    f"Администратор проверил сообщение №{review['source_message_id']}"
                )

            if await rows(
                connection,
                "SELECT 1 FROM moderation_actions WHERE action_key=:key",
                key=action_key,
            ):
                raise Denied(
                    "Операция по этой записи уже зарегистрирована. Проверьте журнал."
                )
            unresolved = await rows(
                connection,
                """
                SELECT 1 FROM moderation_actions previous WHERE previous.chat_id=:chat AND previous.user_id=:user
                AND (previous.status='pending' OR (:action!='unban' AND previous.status IN ('unknown','partially_done')
                    AND NOT EXISTS (SELECT 1 FROM moderation_actions recovery WHERE recovery.chat_id=previous.chat_id
                        AND recovery.user_id=previous.user_id AND recovery.id>previous.id
                        AND recovery.action='unban' AND recovery.status='done')))
                LIMIT 1
            """,
                chat=chat,
                user=target,
                action=action,
            )
            if unresolved:
                raise Denied("Результат предыдущей операции требует сверки в Telegram.")

            consumed = await execute(
                connection,
                """
                UPDATE moderation_confirmations SET consumed_at=:now WHERE token=:token
                AND consumed_at IS NULL AND expires_at>:now
            """,
                now=now,
                token=intent["token"],
            )
            if not consumed.rowcount:
                raise Denied("Подтверждение истекло, отменено или уже использовано.")
            result = await execute(
                connection,
                """
                INSERT INTO moderation_actions(chat_id,user_id,actor_id,action,reason,action_key,status,created_at)
                VALUES(:chat,:user,:actor,:action,:reason,:key,'pending',:at) RETURNING id
            """,
                chat=chat,
                user=target,
                actor=actor,
                action=action,
                reason=reason,
                key=action_key,
                at=now,
            )
            return result.scalar_one()
