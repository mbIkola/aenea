"""Telegram-only text adapter; may share the application's existing client."""

from telethon import errors, types, utils
from telethon.tl.functions.messages import SendMessageRequest
from telethon.tl.types import InputReplyToMessage

from .outbox import Delivery
from .writer import PermanentFailure, RetryLater

PEERS = {"user": types.PeerUser, "chat": types.PeerChat, "channel": types.PeerChannel}


class TelegramWriter:
    def __init__(self, client, *, account_id: int):
        self.client = client
        self.account_id = account_id

    async def prepare(self) -> None:
        # Telethon 1.x reconnect replays pending MTProto requests independently
        # of RPC request_retries. Reject unsafe shared clients; do not mutate Reader.
        if (
            getattr(self.client, "_auto_reconnect", True)
            or getattr(getattr(self.client, "_sender", None), "_auto_reconnect", True)
            or getattr(self.client, "_request_retries", None) != 0
            or getattr(self.client, "flood_sleep_threshold", None) != 0
        ):
            raise PermanentFailure("unsafe_retry_policy")
        me = await self.client.get_me()
        if me is None or me.id != self.account_id:
            raise PermanentFailure("account_mismatch")

    async def _peer(self, destination):
        raw = PEERS[destination.peer_kind](destination.peer_id)
        try:
            peer = await self.client.get_input_entity(raw)
        except ValueError:
            # StringSession does not persist entity/access_hash cache. Existing dialogs
            # can repopulate it; never join or resolve an arbitrary username/phone.
            peer = None
            async for dialog in self.client.iter_dialogs():
                if utils.get_peer_id(dialog.entity) == utils.get_peer_id(raw):
                    peer = dialog.input_entity
                    break
            if peer is None:
                raise PermanentFailure("peer_unavailable") from None
        if utils.get_peer_id(peer) != utils.get_peer_id(raw):
            raise PermanentFailure("peer_mismatch")
        return peer

    async def _reply(self, peer, destination):
        d = destination
        target_id = d.reply_to_message_id or d.thread_id
        if target_id is None:
            return None
        message = await self.client.get_messages(peer, ids=target_id)
        if (
            message is None
            or isinstance(message, types.MessageEmpty)
            or message.id != target_id
            or utils.get_peer_id(message.peer_id) != utils.get_peer_id(peer)
        ):
            raise PermanentFailure("reply_target_unavailable")
        forum = False
        if d.peer_kind == "channel":
            entity = await self.client.get_entity(peer)
            forum = bool(getattr(entity, "forum", False))
        topic = 1 if forum else None
        header = getattr(message, "reply_to", None)
        if isinstance(getattr(message, "action", None), types.MessageActionTopicCreate):
            topic = message.id
        elif getattr(header, "forum_topic", False):
            topic = getattr(header, "reply_to_top_id", None) or header.reply_to_msg_id
        expected = d.thread_id if d.thread_id is not None else (1 if forum else None)
        if topic != expected or (d.thread_id is not None and not forum):
            raise PermanentFailure("reply_topic_mismatch")
        return InputReplyToMessage(
            reply_to_msg_id=target_id,
            top_msg_id=d.thread_id if d.thread_id not in (None, 1, target_id) else None,
        )

    async def send(self, delivery: Delivery) -> int:
        d = delivery.action.destination
        if d.account_id != self.account_id:
            raise PermanentFailure("account_mismatch")
        try:
            await self.prepare()
            peer = await self._peer(d)
            reply = await self._reply(peer, d)
            request = SendMessageRequest(
                peer=peer,
                message=delivery.action.text,
                random_id=delivery.random_id,
                reply_to=reply,
                entities=[],
                no_webpage=True,
            )
            result = await self.client(request)
            if isinstance(result, types.UpdateShortSentMessage):
                return result.id
            for update in getattr(result, "updates", ()):
                if (
                    isinstance(update, types.UpdateMessageID)
                    and update.random_id == delivery.random_id
                ):
                    return update.id
            # An accepted request without a matching receipt is not safe to retry.
            raise RuntimeError("unconfirmed_delivery")
        except (errors.FloodWaitError, errors.SlowModeWaitError) as error:
            raise RetryLater(error.seconds) from None
        except errors.RPCError as error:
            if error.code in (400, 401, 403, 404):
                raise PermanentFailure("telegram_rejected") from None
            raise
