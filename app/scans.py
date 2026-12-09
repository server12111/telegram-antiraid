import asyncio
import csv
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time

from aiogram.exceptions import (
    ClientDecodeError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramServerError,
)
from sqlalchemy import text
from telethon.errors import FloodWaitError, RPCError, ServerError

from app.chats import Denied, require_admin
from app.database import Database, execute, rows
from app.detection import SCAN_ALGORITHM
from app.images import avatar_cluster_members
from app.mtproto import MTProto, ScanPage


async def start_scan(db: Database, chat: int, actor: int) -> int:
    async with db.transaction() as connection:
        if not await rows(
            connection, "SELECT 1 FROM chats WHERE id=:chat AND active=1", chat=chat
        ):
            raise Denied("Чат отключён. Подключите его перед запуском DeepScan.")
        current = await rows(
            connection,
            """
            SELECT id FROM scan_jobs WHERE chat_id=:chat AND status IN ('queued','running','paused')
        """,
            chat=chat,
        )
        if current:
            return current[0]["id"]
        job = (
            await execute(
                connection,
                """
            INSERT INTO scan_jobs(chat_id,requested_by,status,created_at)
            VALUES(:chat,:actor,'queued',:now) RETURNING id
        """,
                chat=chat,
                actor=actor,
                now=int(time()),
            )
        ).scalar_one()
        await execute(
            connection, "INSERT INTO scan_progress(job_id) VALUES(:job)", job=job
        )
        return job


async def set_scan_state(
    db: Database, chat: int, job: int, actor: int, action: str
) -> bool:
    allowed = {
        "pause": ("paused", "queued", "running"),
        "resume": ("queued", "paused", "failed"),
        "cancel": ("cancelled", "paused", "queued", "running", "failed"),
    }
    state, *from_states = allowed[action]
    async with db.transaction() as connection:
        changed = await execute(
            connection,
            """
            UPDATE scan_jobs SET status=:state, requested_by=CASE WHEN :state='queued' THEN :actor ELSE requested_by END,
                error=NULL, finished_at=CASE WHEN :state='cancelled' THEN :now ELSE NULL END
            WHERE chat_id=:chat AND id=:job AND instr(:allowed,'|'||status||'|')>0
            AND (:state!='queued' OR EXISTS (SELECT 1 FROM chats WHERE id=:chat AND active=1))
            AND (:state!='queued' OR NOT EXISTS (SELECT 1 FROM scan_jobs other WHERE other.chat_id=:chat
                AND other.id!=:job AND other.status IN ('queued','running','paused')))
        """,
            chat=chat,
            job=job,
            state=state,
            actor=actor,
            now=int(time()),
            allowed="|" + "|".join(from_states) + "|",
        )
        if changed.rowcount:
            await execute(
                connection,
                """
                UPDATE scan_progress SET revision=revision+1,
                failures=CASE WHEN :resume THEN 0 ELSE failures END WHERE job_id=:job
                """,
                job=job,
                resume=action == "resume",
            )
        return bool(changed.rowcount)


class ScanWorker:
    def __init__(self, db: Database, bot, mtproto: MTProto | None) -> None:
        self.db = db
        self.bot = bot
        self.mtproto = mtproto
        self.mtproto_ready_at = None

    async def step(self) -> bool:
        if not self.mtproto:
            return False
        if self.mtproto_ready_at is None:
            stored = await self.db.one(
                "SELECT value FROM runtime_state WHERE key='mtproto_ready_at'"
            )
            self.mtproto_ready_at = stored["value"] if stored else 0
        if self.mtproto_ready_at > time():
            return False
        job = await self._claim()
        if not job:
            return False
        try:
            await require_admin(self.bot, job["chat_id"], job["requested_by"])
            expected = job["expected_count"]
            if expected is None:
                expected = await self.bot.get_chat_member_count(job["chat_id"])
            page = await self.mtproto.page(
                job["chat_id"], job["kind"], job["username"], job["page_offset"]
            )
            await self._save(job, page, expected)
        except FloodWaitError as issue:
            self.mtproto_ready_at = int(time()) + issue.seconds + 1
            await self.db.write(
                """
                INSERT INTO runtime_state VALUES('mtproto_ready_at',:at) ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """,
                at=self.mtproto_ready_at,
            )
            await self._defer(job, issue.seconds + 1)
        except TelegramRetryAfter as issue:
            await self._defer(job, issue.retry_after + 1)
        except (
            Denied,
            TelegramBadRequest,
            TelegramForbiddenError,
            TelegramMigrateToChat,
            TelegramNotFound,
        ):
            await self._stop(
                job,
                "paused",
                "Telegram не подтвердил права. Администратор может продолжить аудит.",
            )
        except (
            ServerError,
            OSError,
            TimeoutError,
            TelegramNetworkError,
            TelegramServerError,
            ClientDecodeError,
        ):
            if job["failures"] < 5:
                await self._defer(job, 2 ** (job["failures"] + 2), failure=True)
            else:
                await self._stop(
                    job,
                    "failed",
                    "Telegram временно недоступен. Продолжите сканирование позже.",
                )
        except (RPCError, PermissionError, ValueError) as issue:
            await self._stop(
                job,
                "failed",
                f"Список MTProto недоступен ({type(issue).__name__}). Проверьте права и доступ к чату.",
            )
        return True

    async def _claim(self) -> dict | None:
        async with self.db.transaction() as connection:
            eligible = await rows(
                connection,
                """
                SELECT j.*,p.page_offset,p.failures,p.revision,c.kind,c.username FROM scan_jobs j
                JOIN scan_progress p ON p.job_id=j.id JOIN chats c ON c.id=j.chat_id
                WHERE j.status IN ('queued','running') AND c.active=1 AND p.next_at<=:now
                ORDER BY p.next_at,j.id LIMIT 1
            """,
                now=int(time()),
            )
            if not eligible:
                return None
            job = eligible[0]
            job["revision"] += 1
            await execute(
                connection,
                "UPDATE scan_jobs SET status='running' WHERE id=:job",
                job=job["id"],
            )
            await execute(
                connection,
                "UPDATE scan_progress SET revision=:revision WHERE job_id=:job",
                job=job["id"],
                revision=job["revision"],
            )
            return job

    async def _defer(self, job: dict, seconds: int, *, failure: bool = False) -> None:
        await self.db.write(
            """
            UPDATE scan_progress SET next_at=:at, failures=failures+:failure WHERE job_id=:job AND revision=:revision
        """,
            job=job["id"],
            at=int(time()) + seconds,
            failure=int(failure),
            revision=job["revision"],
        )

    async def _stop(self, job: dict, status: str, reason: str) -> None:
        await self.db.write(
            """
            UPDATE scan_jobs SET status=:status,finished_at=:finished,error=:reason WHERE id=:job AND status='running'
            AND EXISTS (SELECT 1 FROM scan_progress WHERE job_id=:job AND revision=:revision)
        """,
            job=job["id"],
            status=status,
            finished=int(time()) if status == "failed" else None,
            reason=reason,
            revision=job["revision"],
        )

    async def _save(self, job: dict, page: ScanPage, expected: int) -> None:
        now = int(time())
        job_id = job["id"]
        async with self.db.transaction() as connection:
            changed = await execute(
                connection,
                """
                UPDATE scan_jobs SET expected_count=:expected WHERE id=:job AND status='running'
                AND EXISTS(SELECT 1 FROM scan_progress WHERE job_id=:job AND revision=:revision)
                AND EXISTS(SELECT 1 FROM chats WHERE id=scan_jobs.chat_id AND active=1)
            """,
                job=job_id,
                expected=expected,
                revision=job["revision"],
            )
            if not changed.rowcount:
                return
            if page.members:
                await connection.execute(
                    text("""
                    INSERT INTO scan_members(job_id,user_id,joined_at,deleted,is_bot,contacted_profile,assessment,reasons)
                    VALUES(:job,:user,:joined,:deleted,:bot,:available,:action,:reasons)
                    ON CONFLICT(job_id,user_id) DO NOTHING
                """),
                    [
                        {
                            "job": job_id,
                            "user": member.user_id,
                            "joined": member.joined_at,
                            "deleted": member.deleted,
                            "bot": member.is_bot,
                            "available": member.available,
                            "action": member.assessment.action,
                            "reasons": json.dumps(
                                member.assessment.reasons, ensure_ascii=False
                            ),
                        }
                        for member in page.members
                    ],
                )
                photos = [
                    {
                        "job": job_id,
                        "user": m.user_id,
                        "sha256": m.photo.sha256,
                        "phash": m.photo.phash,
                        "dhash": m.photo.dhash,
                    }
                    for m in page.members
                    if m.photo is not None
                ]
                if photos:
                    await connection.execute(
                        text("""
                        INSERT INTO profile_fingerprints VALUES(:job,:user,:sha256,:phash,:dhash)
                        ON CONFLICT(job_id,user_id) DO NOTHING
                    """),
                        photos,
                    )
            await execute(
                connection,
                """
                UPDATE scan_progress SET page_offset=page_offset+:consumed,next_at=:now+1,failures=0 WHERE job_id=:job
            """,
                consumed=page.consumed,
                now=now,
                job=job_id,
            )
            if not page.done:
                return
            await self._review_photo_matches(connection, job_id)
            await execute(
                connection,
                """
                INSERT INTO detection_clusters(job_id,bucket,size,suspicious)
                WITH windows AS (
                    SELECT joined_at/300*300 AS bucket,count(*) AS n,
                           sum(CASE WHEN assessment='review' THEN 1 ELSE 0 END) AS flagged
                    FROM scan_members WHERE job_id=:job AND joined_at IS NOT NULL GROUP BY 1
                ), baseline AS (SELECT avg(n) AS mean FROM windows)
                SELECT :job,bucket,n,flagged FROM windows,baseline
                WHERE n>=max(10,mean*3) AND flagged>=2
            """,
                job=job_id,
            )
            await execute(
                connection,
                """
                UPDATE scan_jobs SET status='done',finished_at=:now WHERE id=:job
            """,
                job=job_id,
                now=now,
            )
            await execute(
                connection,
                """
                INSERT INTO notifications(chat_id,user_id,message,ref_kind,ref_id)
                VALUES(:chat,:user,'DeepScan завершён. Отчёт доступен в меню чата.','scan',:job)
                ON CONFLICT DO NOTHING
            """,
                chat=job["chat_id"],
                user=job["requested_by"],
                job=job_id,
            )

    async def _review_photo_matches(self, connection, job: int) -> None:
        candidates = await rows(
            connection,
            """
            WITH buckets AS (
                SELECT joined_at/300*300 AS bucket,count(*) AS size FROM scan_members
                WHERE job_id=:job AND joined_at IS NOT NULL GROUP BY 1
            )
            SELECT f.user_id,f.sha256,f.phash,f.dhash,b.bucket FROM profile_fingerprints f
            JOIN scan_members m ON m.job_id=f.job_id AND m.user_id=f.user_id
            JOIN buckets b ON b.bucket=m.joined_at/300*300
            WHERE f.job_id=:job AND m.assessment='allow' AND b.size>=max(10,(SELECT avg(size)*3 FROM buckets))
            ORDER BY b.size DESC, b.bucket, f.user_id LIMIT 512
        """,
            job=job,
        )
        if not candidates:
            return
        matches = await asyncio.to_thread(avatar_cluster_members, candidates)
        selected = [
            {
                "job": job,
                "user": user,
                "reasons": json.dumps(
                    [
                        "Сходство аватарок и совпадение времени вступления в аномальном окне"
                    ],
                    ensure_ascii=False,
                ),
            }
            for user in matches
        ]
        if selected:
            await connection.execute(
                text("""
                UPDATE scan_members SET assessment='review',reasons=:reasons
                WHERE job_id=:job AND user_id=:user AND assessment='allow'
            """),
                selected,
            )


async def report(db: Database, chat: int, job: int) -> dict | None:
    return await db.one(
        """
        SELECT j.id,j.status,j.error,j.expected_count,p.page_offset,
            count(m.user_id) AS received, coalesce(sum(m.contacted_profile),0) AS checked,
            count(CASE WHEN m.assessment='allow' THEN 1 END) AS allowed,
            count(CASE WHEN m.assessment='review' THEN 1 END) AS review,
            count(CASE WHEN m.assessment='recheck' THEN 1 END) AS unavailable,
            count(CASE WHEN m.assessment='deleted' THEN 1 END) AS deleted,
            count(m.joined_at) AS known_dates,
            (SELECT count(*) FROM profile_fingerprints WHERE job_id=j.id) AS photo_count,
            (SELECT count(*) FROM detection_clusters WHERE job_id=j.id) AS clusters
        FROM scan_jobs j JOIN scan_progress p ON p.job_id=j.id
        LEFT JOIN scan_members m ON m.job_id=j.id WHERE j.chat_id=:chat AND j.id=:job
        GROUP BY j.id
    """,
        chat=chat,
        job=job,
    )


def save_report(directory: Path, summary: dict) -> Path:
    destination = directory / f"scan-{summary['id']}.csv"
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8-sig",
            newline="",
            dir=directory,
            prefix=".report-",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            writer = csv.writer(stream)
            writer.writerow(["Показатель", "Значение"])
            for field, label in REPORT_FIELDS.items():
                writer.writerow(
                    [
                        label,
                        summary[field] if summary[field] is not None else "неизвестно",
                    ]
                )
            writer.writerow(["Методика", SCAN_ALGORITHM])
            writer.writerow(["Фактически удалено аудитом", 0])
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return destination


REPORT_FIELDS = {
    "expected_count": "Число участников по Telegram на начало аудита",
    "received": "Получено уникальных участников",
    "checked": "Профилей проверено",
    "known_dates": "Участников с доступной датой вступления",
    "photo_count": "Аватарок проверено",
    "allowed": "Без оснований для проверки",
    "review": "Требуют ручной проверки",
    "unavailable": "Профили недоступны",
    "deleted": "Удалённые аккаунты по Telegram",
    "clusters": "Временные кластеры для проверки",
}
