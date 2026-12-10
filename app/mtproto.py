import asyncio
from collections import OrderedDict
from dataclasses import dataclass

from telethon import TelegramClient, functions, types, utils
from telethon.errors import BadRequestError, ForbiddenError
from telethon.sessions import SQLiteSession

from app.config import Settings
from app.detection import Assessment, profile_assessment
from app.images import MAX_AVATAR_BYTES, Fingerprint, fingerprint


@dataclass(frozen=True)
class ScanMember:
    user_id: int
    joined_at: int | None
    deleted: bool
    is_bot: bool
    available: bool
    assessment: Assessment
    photo: Fingerprint | None = None


@dataclass(frozen=True)
class ScanPage:
    members: list[ScanMember]
    consumed: int
    done: bool


class ChatSession(SQLiteSession):
    def _entity_to_row(self, entity):
        if not isinstance(
            entity,
            (types.Chat, types.Channel, types.ChatForbidden, types.ChannelForbidden),
        ):
            return None
        return super()._entity_to_row(entity)


class MTProto:
    def __init__(self, settings: Settings, token: str, bot_id: int) -> None:
        if not settings.api_id or not settings.api_hash:
            raise ValueError("API_ID and API_HASH are required")
        self.token = token
        self.bot_id = bot_id
        self.photo_samples_per_page = settings.photo_samples_per_page
        self.photo_cache: OrderedDict[int, Fingerprint | None] = OrderedDict()
        self.verified_session = False
        self._connection_lock = asyncio.Lock()
        self.client = TelegramClient(
            ChatSession(str(settings.sessions_dir / f"bot-{bot_id}")),
            settings.api_id,
            settings.api_hash.get_secret_value(),
            receive_updates=True,
            catch_up=True,
            flood_sleep_threshold=0,
            request_retries=1,
        )

    async def close(self) -> None:
        self.verified_session = False
        await self.client.disconnect()

    async def _connect(self) -> None:
        async with self._connection_lock:
            if not self.client.is_connected() or not self.verified_session:
                await self.client.start(bot_token=self.token)
                me = await self.client.get_me()
                if not me or me.id != self.bot_id or not me.bot:
                    await self.close()
                    raise PermissionError("MTProto session identity mismatch")
                self.verified_session = True

    async def _channel(
        self, chat_id: int, username: str | None
    ) -> types.InputPeerChannel:
        try:
            peer = await self.client.get_input_entity(chat_id)
        except ValueError:
            if not username:
                raise
            peer = await self.client.get_input_entity("@" + username)
        if (
            not isinstance(peer, types.InputPeerChannel)
            or utils.get_peer_id(peer) != chat_id
        ):
            raise ValueError("MTProto peer does not match requested chat")
        return peer

    async def has_profile_flag(
        self, chat_id: int, username: str | None, user_id: int, joined_at: int
    ) -> bool:
        await self._connect()
        peer = await self._channel(chat_id, username)
        result = await self.client(
            functions.channels.GetParticipantRequest(
                peer, types.InputPeerUser(user_id, 0)
            )
        )
        participant = result.participant
        if (
            not isinstance(participant, types.ChannelParticipant)
            or participant.user_id != user_id
        ):
            return False
        if int(participant.date.timestamp()) != joined_at:
            return False
        return any(
            isinstance(user, types.User)
            and user.id == user_id
            and not (user.min or user.deleted or user.bot)
            and bool(user.scam or user.fake)
            for user in result.users
        )

    async def page(
        self, chat_id: int, kind: str, username: str | None, offset: int
    ) -> ScanPage:
        await self._connect()

        if kind == "group":
            raw_id, peer_kind = utils.resolve_id(chat_id)
            if peer_kind is not types.PeerChat:
                raise ValueError("Unexpected ID for basic group")
            full = await self.client(functions.messages.GetFullChatRequest(raw_id))
            entries = getattr(
                getattr(full.full_chat, "participants", None), "participants", None
            )
            if entries is None:
                raise PermissionError("Basic group member list unavailable")
            users = full.users
            done = True
        else:
            peer = await self._channel(chat_id, username)
            result = await self.client(
                functions.channels.GetParticipantsRequest(
                    peer,
                    types.ChannelParticipantsRecent(),
                    offset,
                    200,
                    0,
                )
            )
            if not isinstance(result, types.channels.ChannelParticipants):
                raise ValueError("Telegram returned no participant page")
            entries = result.participants
            users = result.users
            done = not entries

        users_by_id = {user.id: user for user in users}
        members = []
        photo_budget = self.photo_samples_per_page
        for entry in entries:
            user_id = getattr(entry, "user_id", None)
            if (
                isinstance(entry, types.ChannelParticipantBanned)
                and not entry.left
                and isinstance(entry.peer, types.PeerUser)
            ):
                user_id = entry.peer.user_id
            if not user_id:
                continue
            user = users_by_id.get(user_id)
            available = isinstance(user, types.User) and not user.min
            deleted = bool(getattr(user, "deleted", False))
            is_bot = bool(getattr(user, "bot", False))
            joined = getattr(entry, "date", None)
            assessment = profile_assessment(
                available=available,
                deleted=deleted,
                bot=is_bot,
                scam=bool(getattr(user, "scam", False)),
                fake=bool(getattr(user, "fake", False)),
            )
            photo = None
            if (
                photo_budget
                and available
                and not deleted
                and not is_bot
                and isinstance(user.photo, types.UserProfilePhoto)
            ):
                photo_budget -= 1
                photo = await self._photo(user)
            members.append(
                ScanMember(
                    user_id,
                    int(joined.timestamp()) if joined else None,
                    deleted,
                    is_bot,
                    available,
                    assessment,
                    photo,
                )
            )
        return ScanPage(members, len(entries), done)

    async def _photo(self, user: types.User) -> Fingerprint | None:
        photo_id = user.photo.photo_id
        if photo_id in self.photo_cache:
            self.photo_cache.move_to_end(photo_id)
            return self.photo_cache[photo_id]
        try:
            peer = utils.get_input_peer(user)
        except TypeError:
            return None
        location = types.InputPeerPhotoFileLocation(peer, photo_id, big=False)
        chunk_size = 65536
        data = bytearray()
        download = self.client.iter_download(
            location,
            request_size=chunk_size,
            limit=MAX_AVATAR_BYTES // chunk_size + 1,
            dc_id=user.photo.dc_id,
        )
        try:
            async for chunk in download:
                data.extend(chunk)
                if len(data) > MAX_AVATAR_BYTES:
                    break
        except (BadRequestError, ForbiddenError):
            return None
        finally:
            await download.close()
        result = await asyncio.to_thread(fingerprint, bytes(data))
        self.photo_cache[photo_id] = result
        if len(self.photo_cache) > 1024:
            self.photo_cache.popitem(last=False)
        return result
