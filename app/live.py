import json
from dataclasses import dataclass
from time import time

from app.database import Database, execute, rows
from app.detection import (
    BEHAVIOR_ALGORITHM,
    DAY,
    Assessment,
    behavior_assessment,
    hash_value,
    traffic_signal,
)


@dataclass(frozen=True)
class MemberEvent:
    chat_id: int
    user_id: int
    update_id: int
    happened_at: int
    kind: str
    status: str
    is_bot: bool
    source: str | None = None
    invite_link: str | None = None


class LiveProtection:
    def __init__(self, db: Database, windows: tuple[int, ...]) -> None:
        self.db = db
        self.windows = windows

    async def record(self, event: MemberEvent) -> None:
        async with self.db.transaction() as connection:
            chat = await rows(
                connection,
                """
                SELECT c.connected_at,s.paused,s.mode FROM chats c
                JOIN chat_settings s ON s.chat_id=c.id WHERE c.id=:chat AND c.active=1
            """,
                chat=event.chat_id,
            )
            if not chat or chat[0]["paused"]:
                return
            inserted = await execute(
                connection,
                """
                INSERT INTO member_events(chat_id,update_id,user_id,happened_at,kind,source,link_hash)
                VALUES(:chat,:update,:user,:at,:kind,:source,:link_hash)
                ON CONFLICT(chat_id,update_id) DO NOTHING
            """,
                chat=event.chat_id,
                update=event.update_id,
                user=event.user_id,
                at=event.happened_at,
                kind=event.kind,
                source=event.source,
                link_hash=hash_value(event.invite_link) if event.invite_link else None,
            )
            if not inserted.rowcount:
                return
            if event.kind != "request":
                await execute(
                    connection,
                    """
                    INSERT INTO chat_members(chat_id,user_id,status,is_bot,joined_at,seen_at,last_update)
                    VALUES (:chat,:user,:status,:bot,:joined,:at,:update)
                    ON CONFLICT(chat_id,user_id) DO UPDATE SET status=excluded.status,is_bot=excluded.is_bot,
                    joined_at=coalesce(excluded.joined_at,chat_members.joined_at),
                    seen_at=excluded.seen_at,last_update=excluded.last_update
                    WHERE (excluded.seen_at,excluded.last_update) > (chat_members.seen_at,chat_members.last_update)
                """,
                    chat=event.chat_id,
                    user=event.user_id,
                    status=event.status,
                    bot=event.is_bot,
                    joined=event.happened_at if event.kind == "join" else None,
                    at=event.happened_at,
                    update=event.update_id,
                )
            if event.kind == "join" and int(time()) - event.happened_at < 600:
                await self._traffic(connection, event, chat[0])

    async def _traffic(self, connection, event: MemberEvent, chat: dict) -> None:
        current = event.happened_at
        chat_id = event.chat_id
        recent = await rows(
            connection,
            """
            SELECT 1 FROM detected_incidents WHERE chat_id=:chat AND kind='traffic' AND created_at>=:start
            LIMIT 1
        """,
            chat=chat_id,
            start=current - 900,
        )
        if recent:
            return
        times = await rows(
            connection,
            """
            SELECT count(*) AS n FROM member_events
            WHERE chat_id=:chat AND kind='join' AND happened_at>:start AND happened_at<=:end
        """,
            chat=chat_id,
            start=current - max(self.windows),
            end=current,
        )
        if times[0]["n"] < 8:
            return
        campaigns = await rows(
            connection,
            """
            SELECT starts_at,ends_at,expected_growth FROM advertising_campaigns
            WHERE chat_id=:chat AND starts_at<:end AND ends_at>:start
        """,
            chat=chat_id,
            start=current - max(self.windows),
            end=current,
        )
        for window in self.windows:
            observed = await rows(
                connection,
                """
                SELECT count(*) AS n FROM member_events
                WHERE chat_id=:chat AND kind='join' AND happened_at>:start AND happened_at<=:end
            """,
                chat=chat_id,
                start=current - window,
                end=current,
            )
            count = observed[0]["n"]
            if count < 8:
                continue
            days = min(28, (current - window - chat["connected_at"]) // DAY)
            samples = await rows(
                connection,
                """
                WITH RECURSIVE dates(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM dates WHERE n<:days)
                SELECT dates.n, count(e.id) AS count FROM dates LEFT JOIN member_events e
                  ON e.chat_id=:chat AND e.kind='join'
                  AND e.happened_at>:now-dates.n*86400-:window AND e.happened_at<=:now-dates.n*86400
                WHERE dates.n<=:days GROUP BY dates.n ORDER BY dates.n DESC
            """,
                days=max(0, days),
                chat=chat_id,
                now=current,
                window=window,
            )
            history = [sample["count"] for sample in samples]
            same_weekday = [
                sample["count"] for sample in samples if sample["n"] % 7 == 0
            ]
            expected = sum(
                max(
                    0,
                    min(current, c["ends_at"]) - max(current - window, c["starts_at"]),
                )
                * c["expected_growth"]
                / (c["ends_at"] - c["starts_at"])
                for c in campaigns
            )
            if len(same_weekday) >= 3:
                expected = max(expected, sum(same_weekday) / len(same_weekday))
            if len(history) < 7 and window > 900 and count < 25 * (window / 900) ** 0.5:
                continue
            signal = traffic_signal(count, history, expected)
            if signal.risk:
                baseline = (
                    "собирается"
                    if signal.baseline is None
                    else f"около {signal.baseline:.0f}"
                )
                await self._incident(
                    connection,
                    chat_id,
                    "traffic",
                    current,
                    window,
                    count,
                    signal.baseline,
                    f"Аномалия вступлений: {count} за {window} с. Обычный прирост: {baseline}. Проверьте источник трафика.",
                )
                break

    async def behavior(
        self,
        chat_id: int,
        user_id: int,
        update_id: int,
        at: int,
        content: str,
        host: str | None,
        *,
        message_id: int | None = None,
    ) -> Assessment | None:
        async with self.db.transaction() as connection:
            settings = await rows(
                connection,
                """
                SELECT s.mode FROM chat_settings s JOIN chats c ON c.id=s.chat_id
                WHERE s.chat_id=:chat AND c.active=1 AND s.paused=0
            """,
                chat=chat_id,
            )
            if not settings:
                return None
            fingerprint = hash_value(" ".join(content.casefold().split())[:4096])
            inserted = await execute(
                connection,
                """
                INSERT INTO behavior_events(chat_id,update_id,user_id,content_hash,happened_at)
                VALUES(:chat,:update,:user,:hash,:at) ON CONFLICT(chat_id,update_id) DO NOTHING
            """,
                chat=chat_id,
                user=user_id,
                update=update_id,
                hash=fingerprint,
                at=at,
            )
            if not inserted.rowcount:
                return None
            senders = await rows(
                connection,
                """
                SELECT count(DISTINCT user_id) AS n FROM behavior_events
                WHERE chat_id=:chat AND content_hash=:hash AND happened_at BETWEEN :start AND :end
            """,
                chat=chat_id,
                hash=fingerprint,
                start=at - 120,
                end=at,
            )
            assessment = behavior_assessment(host, senders[0]["n"])
            if assessment.action == "allow":
                return None
            await execute(
                connection,
                """
                INSERT INTO risk_assessments(chat_id,user_id,update_id,created_at,account_risk,confidence,
                                             evidence,algorithm,action,source_message_id,source_domain)
                VALUES(:chat,:user,:update,:at,:score,:confidence,:evidence,:algorithm,:action,:source,:domain)
            """,
                chat=chat_id,
                user=user_id,
                update=update_id,
                at=at,
                score=assessment.score,
                confidence=assessment.confidence,
                evidence=json.dumps(assessment.reasons, ensure_ascii=False),
                algorithm=BEHAVIOR_ALGORITHM,
                action=assessment.action,
                source=message_id if message_id and message_id > 0 else None,
                domain=host,
            )
            if int(time()) - at < 600:
                await self._incident(
                    connection,
                    chat_id,
                    "behavior",
                    at,
                    120,
                    senders[0]["n"],
                    None,
                    f"Сообщения для проверки. {assessment.reasons[0]}.",
                )
            return assessment

    async def _incident(
        self,
        connection,
        chat: int,
        kind: str,
        at: int,
        window: int,
        count: int,
        baseline: float | None,
        message: str,
    ) -> None:
        inserted = await execute(
            connection,
            """
            INSERT INTO detected_incidents(chat_id,kind,created_at,window_seconds,observed,baseline)
            SELECT :chat,:kind,:at,:window,:count,:baseline WHERE NOT EXISTS (
                SELECT 1 FROM detected_incidents WHERE chat_id=:chat AND kind=:kind AND created_at>=:at-900
            ) RETURNING id
        """,
            chat=chat,
            kind=kind,
            at=at,
            window=window,
            count=count,
            baseline=baseline,
        )
        incident_id = inserted.scalar_one_or_none()
        if incident_id is not None:
            await execute(
                connection,
                """
                INSERT INTO notifications(chat_id,user_id,message,ref_kind,ref_id)
                SELECT :chat,user_id,:message,'incident',:incident FROM chat_admins WHERE chat_id=:chat
            """,
                chat=chat,
                incident=incident_id,
                message=message,
            )
